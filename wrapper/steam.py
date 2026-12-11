"""Register the installed game (without the setup UI) as a Steam shortcut."""
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import shlex
import shutil
import struct
import tempfile
import zlib

from .core import (InstallError, compiled_code, game_files, installed_runtime,
                   portable_env, read_state, valid_game)


APP_NAME = "Savage Wind"
ENV_UNSET = (
    "APPIMAGE", "APPDIR", "OWD", "LD_LIBRARY_PATH", "LD_PRELOAD",
    "QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "GTK_PATH",
    "PYTHONPATH", "PYTHONHOME", "SAVAGEWIND_LAUNCHER_EXTRACT",
    "SAVAGEWIND_SETUP_FROM", "SAVAGEWIND_NO_LAUNCHER",
    "SAVAGEWIND_SAVE_DIR", "SAVAGEWIND_SETTINGS", "SAVAGEWIND_GAME_LIB",
)
PORTABLE_ENV = (
    "HOME", "SAVAGEWIND_DATA_ROOT", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
    "XDG_STATE_HOME", "XDG_CACHE_HOME", "MESA_SHADER_CACHE_DIR", "TMPDIR",
    "SAVAGEWIND_GAME_LIB", "SAVAGEWIND_ROMFS_OVERLAY",
)


class SteamError(InstallError):
    """A Steam shortcut cannot be created safely."""


class SteamRunningError(SteamError):
    """Steam must be closed before shortcuts.vdf can be changed."""


@dataclass(frozen=True)
class SteamTarget:
    root: Path
    user_id: str

    @property
    def shortcuts(self):
        return self.root / "userdata" / self.user_id / "config" / "shortcuts.vdf"

    @property
    def label(self):
        kind = "Flatpak" if ".var/app/com.valvesoftware.Steam" in str(self.root) else "Steam"
        return f"{kind} — {self.user_id} ({self.root})"


@dataclass(frozen=True)
class SteamResult:
    target: SteamTarget
    app_id: int
    path: Path
    already_added: bool


def steam_targets(home=None, env=None):
    """Find Steam installations and their signed-in user profiles."""
    home = Path(home or Path.home()).expanduser()
    env = os.environ if env is None else env
    xdg_data = Path(env.get("XDG_DATA_HOME", home / ".local/share")).expanduser()
    candidates = [
        env.get("STEAM_DIR"),
        env.get("STEAM_PATH"),
        xdg_data / "Steam",
        home / ".steam/steam",
        home / ".steam/root",
        home / ".steam/debian-installation",
        home / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
    ]
    roots = []
    seen = set()
    for candidate in candidates:
        if not candidate:
            continue
        try:
            root = Path(candidate).expanduser().resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if root in seen or not (root / "steamapps").is_dir():
            continue
        userdata = root / "userdata"
        if not userdata.is_dir() or userdata.is_symlink():
            continue
        seen.add(root)
        roots.append(root)

    targets = []
    for root in roots:
        try:
            profiles = sorted(root.joinpath("userdata").iterdir(),
                              key=lambda item: item.name)
        except OSError:
            continue
        for profile in profiles:
            if (profile.name.isdecimal() and profile.name != "0"
                    and (profile / "config").is_dir()
                    and not profile.is_symlink()):
                targets.append(SteamTarget(root, profile.name))
    return targets


def steam_running(proc_root="/proc"):
    """Detect the Steam client and web helper without depending on pgrep."""
    try:
        entries = Path(proc_root).iterdir()
    except OSError:
        return False
    for entry in entries:
        if not entry.name.isdecimal():
            continue
        try:
            name = (entry / "comm").read_text(encoding="utf-8").strip().lower()
        except OSError:
            continue
        if name in ("steam", "steam.sh", "steamwebhelper",
                    "com.valvesoftware.steam"):
            return True
        if name in ("bwrap", "flatpak"):
            try:
                command = (entry / "cmdline").read_bytes().lower()
            except OSError:
                continue
            if b"com.valvesoftware.steam" in command:
                return True
    return False


def _read_string(data, offset):
    end = data.find(b"\0", offset)
    if end < 0:
        raise SteamError("O arquivo shortcuts.vdf está incompleto.")
    try:
        value = data[offset:end].decode("utf-8")
    except UnicodeDecodeError as error:
        raise SteamError("O arquivo shortcuts.vdf contém texto inválido.") from error
    return value, end + 1


def _parse_object(data, offset, depth=0):
    if depth > 64:
        raise SteamError("O arquivo shortcuts.vdf excede a profundidade permitida.")
    result = {}
    while offset < len(data):
        kind = data[offset]
        offset += 1
        if kind == 0x08:
            return result, offset
        key, offset = _read_string(data, offset)
        if kind == 0x00:
            value, offset = _parse_object(data, offset, depth + 1)
        elif kind == 0x01:
            value, offset = _read_string(data, offset)
        elif kind == 0x02:
            if offset + 4 > len(data):
                raise SteamError("O arquivo shortcuts.vdf está truncado.")
            value = struct.unpack_from("<i", data, offset)[0]
            offset += 4
        elif kind == 0x03:
            if offset + 4 > len(data):
                raise SteamError("O arquivo shortcuts.vdf está truncado.")
            value = struct.unpack_from("<f", data, offset)[0]
            offset += 4
        else:
            raise SteamError(f"Tipo binário VDF não suportado: 0x{kind:02x}.")
        result[key] = value
    raise SteamError("O arquivo shortcuts.vdf não possui terminador válido.")


def parse_shortcuts(data):
    """Parse Steam's binary KeyValues file and preserve existing shortcut fields."""
    if len(data) > 32 * 1024 * 1024:
        raise SteamError("O arquivo shortcuts.vdf é maior que o limite seguro.")
    if not data:
        raise SteamError("O arquivo shortcuts.vdf existente está vazio.")
    if data[0] != 0x00:
        raise SteamError("O arquivo shortcuts.vdf não é um VDF binário válido.")
    root_name, offset = _read_string(data, 1)
    if root_name.lower() != "shortcuts":
        raise SteamError("O arquivo VDF não contém a raiz shortcuts.")
    shortcuts, offset = _parse_object(data, offset)
    if offset != len(data):
        raise SteamError("O arquivo shortcuts.vdf contém dados extras não reconhecidos.")
    return {"shortcuts": shortcuts}


def _write_object(value):
    chunks = []
    for key, item in value.items():
        if not isinstance(key, str) or "\0" in key:
            raise SteamError("Chave inválida ao gravar shortcuts.vdf.")
        name = key.encode("utf-8") + b"\0"
        if isinstance(item, dict):
            chunks.append(b"\x00" + name + _write_object(item))
        elif isinstance(item, str):
            if "\0" in item:
                raise SteamError("Texto inválido ao gravar shortcuts.vdf.")
            chunks.append(b"\x01" + name + item.encode("utf-8") + b"\0")
        elif isinstance(item, bool):
            chunks.append(b"\x02" + name + struct.pack("<i", int(item)))
        elif isinstance(item, int):
            if not -(2 ** 31) <= item < 2 ** 31:
                raise SteamError("Número fora do intervalo int32 do shortcuts.vdf.")
            chunks.append(b"\x02" + name + struct.pack("<i", item))
        elif isinstance(item, float):
            chunks.append(b"\x03" + name + struct.pack("<f", item))
        else:
            raise SteamError(f"Valor VDF não suportado para a chave {key!r}.")
    return b"".join(chunks) + b"\x08"


def serialize_shortcuts(document):
    shortcuts = document.get("shortcuts")
    if not isinstance(shortcuts, dict):
        raise SteamError("Estrutura shortcuts.vdf inválida.")
    data = b"\x00shortcuts\0" + _write_object(shortcuts)
    parse_shortcuts(data)
    return data


def _field(entry, name, default=None):
    wanted = name.lower()
    for key, value in entry.items():
        if key.lower() == wanted:
            return value
    return default


def _signed_app_id(executable, app_name):
    crc = zlib.crc32((executable + app_name).encode("utf-8")) | 0x80000000
    return crc - 0x100000000 if crc >= 0x80000000 else crc


def _launch_options(root, executable):
    environment = portable_env(root, base={}, play=True)
    values = [f"{key}={environment[key]}" for key in PORTABLE_ENV
              if key in environment]
    arguments = []
    for key in ENV_UNSET:
        arguments.extend(("-u", key))
    arguments.extend(values)
    arguments.extend((str(executable), "--play", str(game_files(root))))
    return shlex.join(arguments)


def _write_shortcuts(path, document):
    path = Path(path)
    folder = path.parent
    if folder.is_symlink():
        raise SteamError("A pasta de configuração da Steam é um link simbólico.")
    folder.mkdir(parents=True, exist_ok=True)
    data = serialize_shortcuts(document)
    previous_mode = None
    backup = None
    existed = path.exists()
    if path.is_symlink():
        raise SteamError("shortcuts.vdf é um link simbólico; nada foi alterado.")
    if path.exists():
        if not path.is_file():
            raise SteamError("shortcuts.vdf não é um arquivo regular.")
        previous_mode = path.stat().st_mode & 0o777
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        backup = path.with_name(f"shortcuts.vdf.savagewind-{stamp}-{os.getpid()}.bak")
        shutil.copy2(path, backup)

    descriptor, temporary = tempfile.mkstemp(prefix=".shortcuts-", dir=folder)
    try:
        with os.fdopen(descriptor, "wb") as target:
            target.write(data)
            target.flush()
            os.fsync(target.fileno())
        os.chmod(temporary, previous_mode if previous_mode is not None else 0o600)
        if steam_running():
            raise SteamRunningError(
                "A Steam foi aberta durante a operação. Feche-a completamente e tente novamente.")
        os.replace(temporary, path)
        directory = os.open(folder, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        verified = parse_shortcuts(path.read_bytes())
        if verified != document:
            raise SteamError("A verificação de shortcuts.vdf falhou após a gravação.")
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        if backup is not None and backup.exists():
            os.replace(backup, path)
        elif not existed and path.exists():
            path.unlink()
        raise
    return backup


def add_game_to_steam(root, target):
    """Create an idempotent Steam entry that invokes AppImage --play directly."""
    if steam_running():
        raise SteamRunningError(
            "Feche a Steam completamente (Steam → Sair) e clique novamente. "
            "A Steam sobrescreve shortcuts.vdf enquanto está aberta.")
    root = Path(root).expanduser().resolve()
    if not valid_game(game_files(root)):
        raise SteamError("Os arquivos do jogo não estão instalados em root/.")
    if not compiled_code(root):
        raise SteamError("Recompile o código nativo do jogo antes de adicioná-lo à Steam.")
    runtime = installed_runtime(root, read_state(root))
    if not runtime or not Path(runtime).is_file() or not os.access(runtime, os.X_OK):
        raise SteamError("O AppImage do jogo não está instalado ou não é executável.")

    env_executable = shutil.which("env") or "/usr/bin/env"
    if not Path(env_executable).is_file():
        raise SteamError("Não foi encontrado /usr/bin/env para iniciar o jogo diretamente.")
    if any("\0" in value or '"' in value for value in
           (env_executable, str(root))):
        raise SteamError("O caminho da instalação contém caracteres incompatíveis com atalhos Steam.")
    executable = f'"{env_executable}"'
    start_dir = f'"{root}"'
    launch_options = _launch_options(root, runtime)
    app_id = _signed_app_id(executable, APP_NAME)
    target_path = target.shortcuts
    try:
        document = parse_shortcuts(target_path.read_bytes()) if target_path.exists() else {
            "shortcuts": {}}
    except OSError as error:
        raise SteamError(f"Não foi possível ler shortcuts.vdf: {error}") from error

    shortcuts = document["shortcuts"]
    if not isinstance(shortcuts, dict):
        raise SteamError("A lista de atalhos existente na Steam está inválida.")
    matching = None
    for key, entry in shortcuts.items():
        if not isinstance(entry, dict):
            continue
        name = _field(entry, "AppName", "")
        options = _field(entry, "LaunchOptions", "")
        if str(name).casefold() == APP_NAME.casefold():
            if (_field(entry, "Exe", "") == executable
                    and str(runtime) in str(options)
                    and "--play" in str(options)):
                matching = key
                break
            raise SteamError(
                "Já existe um atalho chamado Savage Wind com outro executável. "
                "Renomeie ou remova esse atalho na Steam antes de continuar.")

    for key, entry in shortcuts.items():
        if not isinstance(entry, dict) or key == matching:
            continue
        if _field(entry, "appid") == app_id:
            raise SteamError("O AppID calculado já pertence a outro atalho da Steam.")

    entry = shortcuts[matching] if matching is not None else {}
    previous_entry = dict(entry)
    values = {
        "appid": app_id,
        "AppName": APP_NAME,
        "Exe": executable,
        "StartDir": start_dir,
        "icon": _field(entry, "icon", ""),
        "ShortcutPath": _field(entry, "ShortcutPath", ""),
        "LaunchOptions": launch_options,
        "IsHidden": _field(entry, "IsHidden", 0),
        "AllowDesktopConfig": _field(entry, "AllowDesktopConfig", 1),
        "AllowOverlay": _field(entry, "AllowOverlay", 1),
        "openvr": _field(entry, "openvr", 0),
        "Devkit": _field(entry, "Devkit", 0),
        "DevkitGameID": _field(entry, "DevkitGameID", ""),
        "LastPlayTime": _field(entry, "LastPlayTime", 0),
        "FlatpakAppID": _field(entry, "FlatpakAppID", ""),
        "tags": _field(entry, "tags", {}),
    }
    canonical = {name.casefold() for name in values}
    for key in list(entry):
        if key.casefold() in canonical and key not in values:
            del entry[key]
    entry.update(values)
    already_added = matching is not None
    if matching is not None and entry == previous_entry:
        return SteamResult(target, app_id, target_path, True)
    if matching is None:
        numeric = [int(key) for key in shortcuts if str(key).isdecimal()]
        next_key = str(max(numeric, default=-1) + 1)
        shortcuts[next_key] = entry

    _write_shortcuts(target_path, document)
    return SteamResult(target, app_id, target_path, already_added)
