#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
advanced_launcher.py
=====================================================================
⚙️🩸 ENGRANAJES ARCANOS — Sala de Control del Guardián de la Máquina
=====================================================================
Launcher avanzado y modular para gestionar un servidor de Minecraft
multi-version dentro de GitHub Codespaces (GNU/Linux).

Módulos incluidos:
  1. Arquitectura de archivos aislada (.msx_data/engines/)
  2. Gestión automática de entornos Java portátiles
  3. Detección de hardware y cálculo dinámico de flags de Java
  4. Control de puertos + integración Playit.gg vía Podman
  5. Menú adaptativo en terminal (primer inicio vs. uso normal)
  6. Sistema blindado de copias de seguridad hacia Google Drive (rclone)
  7. Puente con Discord: webhook de estado + bot con consola remota

Dependencias externas (instalar en el Codespace):
    pip install psutil rich requests discord.py

Herramientas de sistema requeridas:
    - podman        (para el contenedor de playit-agent)
    - rclone        (configurado previamente: `rclone config`, remoto "gdrive")
    - curl / tar     (para descargar JDKs portátiles)

NOTA: Este script asume un remoto de rclone ya configurado llamado
"gdrive". Si usas otro nombre, ajusta RCLONE_REMOTE en Config.
=====================================================================
"""

from __future__ import annotations

import os
import sys
import re
import io
import json
import time
import shutil
import signal
import socket
import getpass
import platform
import subprocess
import threading
import asyncio
import tarfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# ---------------------------------------------------------------------------
# Dependencias de terceros (con fallback amigable si faltan)
# ---------------------------------------------------------------------------
try:
    import psutil
except ImportError:
    print("[FATAL] Falta 'psutil'. Instala con: pip install psutil")
    sys.exit(1)

try:
    import requests
except ImportError:
    print("[FATAL] Falta 'requests'. Instala con: pip install requests")
    sys.exit(1)

try:
    from rich.console import Console
    from rich.progress import (
        Progress, BarColumn, DownloadColumn, TransferSpeedColumn,
        TimeRemainingColumn, TextColumn,
    )
    from rich.panel import Panel
    from rich.table import Table
    RICH_OK = True
except ImportError:
    RICH_OK = False

console = Console() if RICH_OK else None


def log(msg: str, style: str = "") -> None:
    """Impresión unificada; usa 'rich' si está disponible."""
    if RICH_OK:
        console.print(msg, style=style)
    else:
        print(msg)


# ---------------------------------------------------------------------------
# 0. RUTAS BASE Y CONFIGURACIÓN GLOBAL
# ---------------------------------------------------------------------------
ROOT_DIR = Path(__file__).resolve().parent
DATA_DIR = ROOT_DIR / ".msx_data"
ENGINES_DIR = DATA_DIR / "engines"
JAVA_DIR = DATA_DIR / "java"
ACTIVE_DIR = ROOT_DIR / "active_server"          # servidor actualmente en ejecución
BACKUPS_DIR = DATA_DIR / "backups"
CONFIG_FILE = ROOT_DIR / ".config.json"

USER_ESSENTIAL_ITEMS = ["world", "server.properties", "whitelist.json", "ops.json"]

MC_PORT = 25565
PLAYIT_CONTAINER_NAME = "playit"
RCLONE_REMOTE = "gdrive"          # nombre del remoto configurado con `rclone config`
RCLONE_REMOTE_PATH = "MinecraftBackups"

JDK_LINKS = {
    "17": "https://api.adoptium.net/v3/binary/latest/17/ga/linux/x64/jdk/hotspot/normal/eclipse",
    "21": "https://api.adoptium.net/v3/binary/latest/21/ga/linux/x64/jdk/hotspot/normal/eclipse",
}

# Software soportado -> versión de Java requerida
SOFTWARE_JAVA_REQUIREMENT = {
    "vanilla": "21",
    "paper": "21",
    "purpur": "21",
    "fabric": "21",
    "forge": "17",
}

for d in (DATA_DIR, ENGINES_DIR, JAVA_DIR, BACKUPS_DIR):
    d.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# 1. CONFIGURACIÓN PERSISTENTE (.config.json)
# ---------------------------------------------------------------------------
@dataclass
class AppConfig:
    first_run_done: bool = False
    active_software: str = ""
    active_mc_version: str = ""
    playit_secret_key: str = ""
    discord_webhook_url: str = ""
    discord_bot_token: str = ""
    discord_console_channel_id: str = ""
    rclone_remote: str = RCLONE_REMOTE
    rclone_remote_path: str = RCLONE_REMOTE_PATH

    @classmethod
    def load(cls) -> "AppConfig":
        if CONFIG_FILE.exists():
            try:
                data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                return cls(**{**cls().__dict__, **data})
            except (json.JSONDecodeError, TypeError) as e:
                log(f"[!] Config corrupta, se regenerará: {e}", "yellow")
        return cls()

    def save(self) -> None:
        CONFIG_FILE.write_text(
            json.dumps(self.__dict__, indent=2, ensure_ascii=False), encoding="utf-8"
        )


# ---------------------------------------------------------------------------
# 2. DETECCIÓN DE HARDWARE Y CÁLCULO DE FLAGS JAVA
# ---------------------------------------------------------------------------
class HardwareInspector:
    """Auto-detecta CPU/RAM del Codespace y deriva los flags -Xms/-Xmx."""

    @staticmethod
    def snapshot() -> dict:
        vm = psutil.virtual_memory()
        return {
            "cpu_cores": psutil.cpu_count(logical=True) or 1,
            "cpu_percent": psutil.cpu_percent(interval=0.3),
            "total_ram_gb": round(vm.total / (1024 ** 3), 1),
            "available_ram_gb": round(vm.available / (1024 ** 3), 1),
            "used_ram_percent": vm.percent,
        }

    @staticmethod
    def java_memory_flags(total_ram_gb: float) -> tuple[str, str]:
        """
        Reglas:
          ~8 GB  -> -Xms2G -Xmx6G   (deja 2GB libres para SO/agente de red)
          ~16 GB -> -Xms4G -Xmx12G  (ideal para modpacks pesados)
          Cualquier otro caso -> escala proporcionalmente dejando ~25% libre.
        """
        if 7 <= total_ram_gb <= 9:
            return "-Xms2G", "-Xmx6G"
        if 15 <= total_ram_gb <= 17:
            return "-Xms4G", "-Xmx12G"

        # Fallback dinámico: reserva 25% (mínimo 1GB) para el sistema
        reserved = max(1.0, total_ram_gb * 0.25)
        usable = max(1.0, total_ram_gb - reserved)
        xmx = max(1, int(usable))
        xms = max(1, int(usable * 0.4))
        return f"-Xms{xms}G", f"-Xmx{xmx}G"

    @classmethod
    def report_panel(cls) -> None:
        snap = cls.snapshot()
        xms, xmx = cls.java_memory_flags(snap["total_ram_gb"])
        if RICH_OK:
            table = Table(title="🔮 Augurios del Sistema — Lectura del Núcleo", expand=False,
                          border_style="magenta")
            table.add_column("Runa", style="bold")
            table.add_column("Valor")
            table.add_row("⚙️ Núcleos CPU", str(snap["cpu_cores"]))
            table.add_row("🔥 Uso CPU", f"{snap['cpu_percent']}%")
            table.add_row("🩸 RAM Total", f"{snap['total_ram_gb']} GB")
            table.add_row("💠 RAM Disponible", f"{snap['available_ram_gb']} GB")
            table.add_row("📜 Flags Java forjados", f"{xms} {xmx}")
            console.print(table)
        else:
            print(json.dumps(snap, indent=2))
            print(f"Flags Java: {xms} {xmx}")


# ---------------------------------------------------------------------------
# 3. GESTIÓN DE ENTORNOS JAVA PORTÁTILES
# ---------------------------------------------------------------------------
class JavaManager:
    """Descarga y localiza JDKs portátiles dentro de .msx_data/java/<version>/"""

    def __init__(self, java_dir: Path = JAVA_DIR):
        self.java_dir = java_dir

    def _version_dir(self, version: str) -> Path:
        return self.java_dir / version

    def is_installed(self, version: str) -> bool:
        bin_path = self._version_dir(version) / "bin" / "java"
        return bin_path.exists()

    def java_bin(self, version: str) -> str:
        return str(self._version_dir(version) / "bin" / "java")

    def ensure_installed(self, version: str) -> str:
        """Devuelve la ruta al binario 'java'; descarga el JDK si falta."""
        if self.is_installed(version):
            log(f"[✓] El núcleo arcano Java {version} ya reposa forjado en la cripta local.", "green")
            return self.java_bin(version)

        url = JDK_LINKS.get(version)
        if not url:
            raise RuntimeError(f"No existe runa de invocación registrada para Java {version}")

        target_dir = self._version_dir(version)
        target_dir.mkdir(parents=True, exist_ok=True)
        archive_path = target_dir / "jdk.tar.gz"

        log(f"[…] ⚙️ Forjando el núcleo arcano Java {version} (esto puede tardar unos minutos)…", "cyan")
        self._download_with_progress(url, archive_path)

        log("[…] 🔨 Templando y extrayendo el núcleo…", "cyan")
        with tarfile.open(archive_path, "r:gz") as tar:
            tar.extractall(target_dir)

        # El tar suele contener una subcarpeta jdk-XX.../ -> aplanar
        extracted = [p for p in target_dir.iterdir() if p.is_dir()]
        if extracted:
            inner = extracted[0]
            for item in inner.iterdir():
                shutil.move(str(item), str(target_dir / item.name))
            inner.rmdir()

        archive_path.unlink(missing_ok=True)
        os.chmod(self.java_bin(version), 0o755)
        log(f"[✓] Núcleo arcano Java {version} sellado en {target_dir}", "green")
        return self.java_bin(version)

    @staticmethod
    def _download_with_progress(url: str, dest: Path) -> None:
        with requests.get(url, stream=True, timeout=60) as r:
            r.raise_for_status()
            total = int(r.headers.get("content-length", 0))
            if RICH_OK:
                with Progress(
                    TextColumn("[cyan]{task.description}"),
                    BarColumn(), DownloadColumn(), TransferSpeedColumn(),
                    TimeRemainingColumn(),
                ) as progress:
                    task = progress.add_task("Forjando núcleo (JDK)", total=total or None)
                    with open(dest, "wb") as f:
                        for chunk in r.iter_content(chunk_size=1024 * 256):
                            f.write(chunk)
                            progress.update(task, advance=len(chunk))
            else:
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1024 * 256):
                        f.write(chunk)


# ---------------------------------------------------------------------------
# 4. ARQUITECTURA DE MOTORES Y MIGRACIÓN DE MUNDO
# ---------------------------------------------------------------------------
class EngineManager:
    """
    Cada software/version vive de forma aislada en:
        .msx_data/engines/<software>-<version>/server.jar (+ libs, etc.)
    Solo los archivos "de usuario" (mundo, config, listas) migran entre
    instancias activas, evitando mover JARs pesados innecesariamente.
    """

    def __init__(self, engines_dir: Path = ENGINES_DIR, active_dir: Path = ACTIVE_DIR):
        self.engines_dir = engines_dir
        self.active_dir = active_dir
        self.active_dir.mkdir(parents=True, exist_ok=True)

    def engine_slot(self, software: str, mc_version: str) -> Path:
        slot = self.engines_dir / f"{software}-{mc_version}"
        slot.mkdir(parents=True, exist_ok=True)
        return slot

    def has_jar(self, software: str, mc_version: str) -> bool:
        slot = self.engine_slot(software, mc_version)
        return any(slot.glob("*.jar"))

    def switch_to(self, software: str, mc_version: str) -> None:
        """
        Migra los archivos esenciales del usuario desde active_dir hacia el
        slot del motor anterior (si existía), y luego trae los del nuevo
        motor hacia active_dir. El .jar se queda fijo en su propio slot.
        """
        prev_marker = self.active_dir / ".engine_marker.json"
        if prev_marker.exists():
            prev = json.loads(prev_marker.read_text(encoding="utf-8"))
            prev_slot = self.engine_slot(prev["software"], prev["mc_version"])
            self._move_user_files(self.active_dir, prev_slot)
            log(f"[↺] 🩸 El grimorio del mundo regresa a su cripta: {prev_slot.name}", "cyan")

        new_slot = self.engine_slot(software, mc_version)
        self._move_user_files(new_slot, self.active_dir)

        prev_marker.write_text(
            json.dumps({"software": software, "mc_version": mc_version}), encoding="utf-8"
        )
        log(f"[✓] ⚙️ Engranaje activo cambiado a {software} {mc_version}", "green")

    @staticmethod
    def _move_user_files(src: Path, dst: Path) -> None:
        dst.mkdir(parents=True, exist_ok=True)
        for name in USER_ESSENTIAL_ITEMS:
            s = src / name
            if s.exists():
                d = dst / name
                if d.exists():
                    if d.is_dir():
                        shutil.rmtree(d)
                    else:
                        d.unlink()
                shutil.move(str(s), str(d))

    def active_jar(self) -> Optional[Path]:
        marker = self.active_dir / ".engine_marker.json"
        if not marker.exists():
            return None
        info = json.loads(marker.read_text(encoding="utf-8"))
        slot = self.engine_slot(info["software"], info["mc_version"])
        jars = list(slot.glob("*.jar"))
        return jars[0] if jars else None


# ---------------------------------------------------------------------------
# 5. CONTROL DE PUERTOS
# ---------------------------------------------------------------------------
class PortGuardian:
    """Detecta y libera procesos fantasma que ocupen el puerto de Minecraft."""

    @staticmethod
    def is_port_busy(port: int = MC_PORT) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.5)
            return s.connect_ex(("127.0.0.1", port)) == 0

    @staticmethod
    def kill_process_on_port(port: int = MC_PORT) -> None:
        killed_any = False
        for conn in psutil.net_connections(kind="inet"):
            if conn.laddr and conn.laddr.port == port and conn.pid:
                try:
                    proc = psutil.Process(conn.pid)
                    log(f"[⚠] 👻 Un espectro ocupa el portal {port} (PID {conn.pid}, {proc.name()}). Exorcizando…", "yellow")
                    proc.kill()
                    killed_any = True
                except (psutil.NoSuchProcess, psutil.AccessDenied) as e:
                    log(f"[!] No se pudo exorcizar al PID {conn.pid}: {e}", "red")
        if not killed_any:
            log(f"[✓] 🔓 El portal {port} está sellado y libre.", "green")

    @classmethod
    def ensure_free(cls, port: int = MC_PORT) -> None:
        if cls.is_port_busy(port):
            cls.kill_process_on_port(port)
            time.sleep(1.0)


# ---------------------------------------------------------------------------
# 6. INTEGRACIÓN PLAYIT.GG (PODMAN, VIDA INDEPENDIENTE DEL SERVIDOR MC)
# ---------------------------------------------------------------------------
class PlayitManager:
    """
    Administra el contenedor podman de playit-agent de forma persistente:
    su ciclo de vida NO depende del proceso de Minecraft, para mantener
    la misma IP/túnel externo fijo entre reinicios del servidor.

    Temáticamente, este es el "Portal Umbrío": una vez abierto hacia el
    exterior, permanece encendido aunque los engranajes internos se detengan.
    """

    def __init__(self, secret_key: str, container_name: str = PLAYIT_CONTAINER_NAME):
        self.secret_key = secret_key
        self.container_name = container_name

    def _container_exists(self) -> bool:
        result = subprocess.run(
            ["podman", "ps", "-a", "--format", "{{.Names}}"],
            capture_output=True, text=True,
        )
        return self.container_name in result.stdout.split()

    def _container_running(self) -> bool:
        result = subprocess.run(
            ["podman", "ps", "--format", "{{.Names}}"],
            capture_output=True, text=True,
        )
        return self.container_name in result.stdout.split()

    def ensure_running(self) -> None:
        if not shutil.which("podman"):
            log("[!] 'podman' no está instalado en este Codespace. Instálalo para usar Playit.", "red")
            return

        if not self._container_exists():
            log("[…] 🌀 Trazando el Portal Umbrío hacia el exterior…", "cyan")
            subprocess.run([
                "podman", "create", "--name", self.container_name, "-it", "--net=host",
                "-e", f"SECRET_KEY={self.secret_key}",
                "ghcr.io/playit-cloud/playit-agent:0.17",
            ], check=True)

        if not self._container_running():
            log("[…] 🩸 Abriendo el Portal Umbrío (vive independiente del engranaje MC)…", "cyan")
            subprocess.run(["podman", "start", self.container_name], check=True)
        else:
            log("[✓] 🌀 El Portal Umbrío ya está abierto (persiste entre reinicios).", "green")

    def fetch_status_ip(self) -> str:
        """Lee los logs recientes del contenedor buscando la IP del túnel."""
        result = subprocess.run(
            ["podman", "logs", "--tail", "80", self.container_name],
            capture_output=True, text=True,
        )
        match = re.search(r"([a-zA-Z0-9\.\-]+\.joinmc\.link:\d+|\d{1,3}(?:\.\d{1,3}){3}:\d+)", result.stdout)
        return match.group(1) if match else "IP aún no disponible (revisa logs de playit)"

    def stop(self) -> None:
        # Intencionalmente NO se detiene automáticamente al apagar Minecraft;
        # solo se expone para un apagado manual explícito desde el menú.
        subprocess.run(["podman", "stop", self.container_name], check=False)
        log("[✓] 🌀 El Portal Umbrío ha sido cerrado manualmente.", "yellow")


# ---------------------------------------------------------------------------
# 7. NOTIFICADOR DE DISCORD (WEBHOOK)
# ---------------------------------------------------------------------------
class DiscordNotifier:
    def __init__(self, webhook_url: str):
        self.webhook_url = webhook_url

    def send(self, content: str = "", embed: Optional[dict] = None) -> None:
        if not self.webhook_url:
            return
        payload = {"content": content}
        if embed:
            payload["embeds"] = [embed]
        try:
            requests.post(self.webhook_url, json=payload, timeout=10)
        except requests.RequestException as e:
            log(f"[!] Fallo enviando a Discord: {e}", "red")

    def send_server_online(self, ip: str, software: str, mc_version: str) -> None:
        embed = {
            "title": "⚙️🩸 Los Engranajes Han Despertado",
            "description": "El núcleo arcano ronronea y el portal se abre hacia el exterior.",
            "color": 0x6E1E9C,  # púrpura arcano
            "fields": [
                {"name": "🔧 Motor", "value": f"{software} {mc_version}", "inline": True},
                {"name": "🌀 Portal (IP)", "value": f"`{ip}`", "inline": True},
            ],
            "footer": {"text": "Crónica Arcana · Engranajes Arcanos"},
        }
        self.send(embed=embed)

    def send_status_report(self, snap: dict) -> None:
        embed = {
            "title": "📜 Augurios de la Máquina",
            "color": 0x8B0000,  # rojo sangre
            "fields": [
                {"name": "⚙️ CPU", "value": f"{snap['cpu_percent']}%", "inline": True},
                {"name": "🩸 RAM usada", "value": f"{snap['used_ram_percent']}%", "inline": True},
                {"name": "💠 RAM disponible", "value": f"{snap['available_ram_gb']} GB", "inline": True},
            ],
            "footer": {"text": "Crónica Arcana · Engranajes Arcanos"},
        }
        self.send(embed=embed)


# ---------------------------------------------------------------------------
# 8. SERVIDOR MINECRAFT (PROCESO JAVA CON STDIN/STDOUT VIVOS)
# ---------------------------------------------------------------------------
class MinecraftProcess:
    """Envuelve el proceso `java -jar server.jar` con acceso a stdin/stdout."""

    def __init__(self, java_bin: str, jar_path: Path, xms: str, xmx: str, work_dir: Path):
        self.java_bin = java_bin
        self.jar_path = jar_path
        self.xms = xms
        self.xmx = xmx
        self.work_dir = work_dir
        self.process: Optional[subprocess.Popen] = None
        self._last_output_buffer: list[str] = []
        self._buffer_lock = threading.Lock()

    def start(self) -> None:
        cmd = [
            self.java_bin, self.xms, self.xmx,
            "-XX:+UseG1GC", "-jar", str(self.jar_path), "nogui",
        ]
        log(f"[▶] ⚙️ Encendiendo los engranajes: {' '.join(cmd)}", "bold cyan")
        self.process = subprocess.Popen(
            cmd, cwd=self.work_dir,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1,
        )
        threading.Thread(target=self._reader_loop, daemon=True).start()

    def _reader_loop(self) -> None:
        assert self.process and self.process.stdout
        for line in self.process.stdout:
            print(line, end="")
            with self._buffer_lock:
                self._last_output_buffer.append(line)
                if len(self._last_output_buffer) > 200:
                    self._last_output_buffer.pop(0)

    def send_command(self, command: str) -> None:
        if self.process and self.process.stdin and self.process.poll() is None:
            self.process.stdin.write(command.strip() + "\n")
            self.process.stdin.flush()

    def capture_recent_output(self, since_lines: int = 20) -> str:
        with self._buffer_lock:
            return "".join(self._last_output_buffer[-since_lines:])

    def is_alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def graceful_shutdown(self, timeout: int = 90) -> None:
        """Secuencia inquebrantable: save-all -> stop -> esperar muerte limpia."""
        if not self.is_alive():
            return
        log("[…] 📜 Sellando el mundo (/save-all)…", "cyan")
        self.send_command("save-all")
        time.sleep(5)
        log("[…] 🩸 Deteniendo los engranajes (/stop)…", "cyan")
        self.send_command("stop")

        waited = 0
        while self.is_alive() and waited < timeout:
            time.sleep(1)
            waited += 1
        if self.is_alive():
            log("[!] El engranaje se resiste a detenerse, forzando el cierre…", "red")
            self.process.kill()
        else:
            log("[✓] ⚙️ Los engranajes se han detenido en silencio y limpieza.", "green")


# ---------------------------------------------------------------------------
# 9. SISTEMA BLINDADO DE COPIAS DE SEGURIDAD (rclone -> Google Drive)
# ---------------------------------------------------------------------------
class BackupManager:
    def __init__(self, source_dir: Path, remote: str, remote_path: str):
        self.source_dir = source_dir
        self.remote = remote
        self.remote_path = remote_path

    def _compress(self) -> Path:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        archive_path = BACKUPS_DIR / f"backup_{stamp}.zip"
        log("[…] 📖 Encuadernando el grimorio del mundo (comprimiendo)…", "cyan")

        files = [p for p in self.source_dir.rglob("*") if p.is_file()]
        with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as zf:
            if RICH_OK:
                with Progress(
                    TextColumn("[cyan]Encuadernando el grimorio"), BarColumn(),
                    TextColumn("{task.completed}/{task.total} archivos"),
                ) as progress:
                    task = progress.add_task("zip", total=len(files))
                    for f in files:
                        zf.write(f, f.relative_to(self.source_dir))
                        progress.update(task, advance=1)
            else:
                for f in files:
                    zf.write(f, f.relative_to(self.source_dir))
        return archive_path

    def upload_with_lock(self, notifier: Optional["DiscordNotifier"] = None,
                          max_retries: int = 5) -> bool:
        """
        Bloqueo síncrono: reintenta hasta confirmar la subida exitosa.
        Devuelve True solo cuando Drive confirma la recepción.
        """
        if not shutil.which("rclone"):
            log("[FATAL] 'rclone' no está instalado/configurado. No se puede sellar el grimorio en la cripta.", "red")
            return False

        archive_path = self._compress()
        size_mb = archive_path.stat().st_size / (1024 * 1024)
        log(f"[…] 🕯️ Enviando el grimorio {archive_path.name} ({size_mb:.1f} MB) a la Cripta de Drive…", "cyan")

        attempt = 0
        while attempt < max_retries:
            attempt += 1
            success = self._rclone_copy_with_progress(archive_path)
            if success:
                log("[✓] 📖 El grimorio ha sido sellado con éxito en la Cripta de Drive.", "bold green")
                if notifier:
                    notifier.send(f"💾 Grimorio `{archive_path.name}` sellado correctamente en la Cripta de Drive.")
                return True
            log(f"[!] Intento {attempt}/{max_retries} falló. Reintentando el sellado en 5s…", "yellow")
            time.sleep(5)

        log("[FATAL] El grimorio no pudo sellarse tras varios intentos. La VM NO se apagará.", "red")
        if notifier:
            notifier.send("🔴 El sellado del grimorio falló repetidamente. Requiere intervención manual.")
        return False

    def _rclone_copy_with_progress(self, archive_path: Path) -> bool:
        dest = f"{self.remote}:{self.remote_path}"
        cmd = ["rclone", "copy", str(archive_path), dest, "--progress", "--stats=1s"]
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
            )
            if RICH_OK:
                with Progress(
                    TextColumn("[cyan]Sellando en la Cripta"), BarColumn(),
                    TextColumn("{task.fields[status]}"),
                ) as progress:
                    task = progress.add_task("upload", total=100, status="…")
                    for line in proc.stdout:
                        m = re.search(r"(\d+)%", line)
                        if m:
                            progress.update(task, completed=int(m.group(1)), status=line.strip()[-40:])
            else:
                for line in proc.stdout:
                    print(line, end="")
            proc.wait()
            return proc.returncode == 0
        except Exception as e:
            log(f"[!] Error ejecutando rclone: {e}", "red")
            return False


# ---------------------------------------------------------------------------
# 10. BOT DE DISCORD PARA CONSOLA REMOTA (prefijo "¡ ")
# ---------------------------------------------------------------------------
class ConsoleBridgeBot:
    """
    Requiere `discord.py`. Escucha un canal privado y reenvía comandos con
    el prefijo obligatorio '¡ ' al stdin vivo del proceso de Minecraft.

    Temáticamente, este es el "Heraldo del Engranaje": el mensajero que
    lleva órdenes al núcleo y trae de vuelta sus augurios.
    """
    PREFIX = "¡ "

    def __init__(self, token: str, channel_id: int, mc_process: MinecraftProcess):
        self.token = token
        self.channel_id = channel_id
        self.mc_process = mc_process
        self._client = None

    def run_in_background(self) -> None:
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        try:
            import discord
        except ImportError:
            log("[!] 'discord.py' no instalado; consola remota deshabilitada.", "yellow")
            return

        intents = discord.Intents.default()
        intents.message_content = True
        client = discord.Client(intents=intents)
        self._client = client

        @client.event
        async def on_ready():
            log(f"[✓] 📯 El Heraldo ha llegado a Discord como {client.user}", "green")

        @client.event
        async def on_message(message):
            if message.author.bot or message.channel.id != self.channel_id:
                return
            if not message.content.startswith(self.PREFIX):
                return

            raw_cmd = message.content[len(self.PREFIX):].strip()
            if not raw_cmd:
                return

            self.mc_process.send_command(raw_cmd)
            await asyncio.sleep(1.2)  # dar tiempo a que el servidor responda
            output = self.mc_process.capture_recent_output(15)
            formatted = self._format_output(raw_cmd, output)

            reply = await message.channel.send(formatted)
            # Edición dinámica si sigue llegando output tras el envío inicial
            await asyncio.sleep(1.5)
            more_output = self.mc_process.capture_recent_output(15)
            if more_output != output:
                await reply.edit(content=self._format_output(raw_cmd, more_output))

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.run_until_complete(client.start(self.token))

    @staticmethod
    def _format_output(cmd: str, output: str) -> str:
        if cmd.lower() == "list":
            players = re.findall(r"players online: (.*)", output)
            names = players[0].split(", ") if players and players[0] else []
            body = "\n".join(f"🩸 {n}" for n in names) if names else "Ninguna alma vaga por el mundo."
            return f"**👥 Almas presentes en el engranaje ({len(names)}):**\n```{body}```"
        clean = output.strip()[-1500:] or "(sin eco alguno)"
        return f"**🔧 Orden transmitida:** `{cmd}`\n```{clean}```"


# ---------------------------------------------------------------------------
# 11. ASISTENTE DE PRIMER INICIO
# ---------------------------------------------------------------------------
def first_time_wizard(cfg: AppConfig) -> None:
    log(Panel.fit("🧙‍♂️⚙️ Ritual de Invocación — Primer Encendido de los Engranajes Arcanos",
                  style="bold magenta") if RICH_OK
        else "=== Ritual de Invocación (configuración inicial) ===")

    cfg.playit_secret_key = getpass.getpass("🌀 SECRET_KEY del Portal Umbrío (Playit.gg): ").strip()
    cfg.discord_webhook_url = input("📯 URL del Webhook de Discord (heraldo de estado): ").strip()
    cfg.discord_bot_token = getpass.getpass("📯 Token del Heraldo (bot de consola remota, opcional): ").strip()
    channel = input("🔒 ID del canal privado de Discord para la consola: ").strip()
    cfg.discord_console_channel_id = channel

    remote = input(f"🕯️ Nombre de la Cripta de Drive (remoto rclone) [{RCLONE_REMOTE}]: ").strip()
    cfg.rclone_remote = remote or RCLONE_REMOTE

    print("\n⚙️ Motores disponibles: vanilla, paper, purpur, fabric, forge")
    cfg.active_software = input("Motor inicial: ").strip().lower() or "paper"
    cfg.active_mc_version = input("Versión de Minecraft (ej. 1.21.1): ").strip() or "1.21.1"

    cfg.first_run_done = True
    cfg.save()
    log("[✓] 📜 El pacto ha sido escrito en .config.json", "green")
    log("[i] Deposita el .jar del motor elegido dentro de "
        f"{ENGINES_DIR / (cfg.active_software + '-' + cfg.active_mc_version)}", "cyan")


# ---------------------------------------------------------------------------
# 12. MENÚ PRINCIPAL Y ORQUESTACIÓN
# ---------------------------------------------------------------------------
class LauncherApp:
    def __init__(self):
        self.cfg = AppConfig.load()
        self.engines = EngineManager()
        self.java = JavaManager()
        self.notifier = DiscordNotifier(self.cfg.discord_webhook_url)
        self.mc_process: Optional[MinecraftProcess] = None
        self.playit: Optional[PlayitManager] = None
        self.bot: Optional[ConsoleBridgeBot] = None
        self._stop_event = threading.Event()

    # -- flujo principal -----------------------------------------------
    def run(self) -> None:
        if not self.cfg.first_run_done or not CONFIG_FILE.exists():
            first_time_wizard(self.cfg)

        self.playit = PlayitManager(self.cfg.playit_secret_key)

        while True:
            self._print_menu()
            choice = input("> ").strip()
            if choice == "1":
                self._start_server_flow()
            elif choice == "2":
                self._advanced_settings()
            elif choice == "3":
                self.playit.ensure_running()
                ip = self.playit.fetch_status_ip()
                log(f"[i] IP actual de Playit: {ip}", "cyan")
            elif choice == "4":
                HardwareInspector.report_panel()
            elif choice == "0":
                self._safe_full_shutdown()
                break
            else:
                log("[!] Opción no válida.", "red")

    def _print_menu(self) -> None:
        if RICH_OK:
            console.print(Panel.fit(
                "[1] ⚙️  ENCENDER LOS ENGRANAJES (iniciar servidor)\n"
                "[2] 🔧 Ajustes Avanzados (cambiar motor/reinstalar)\n"
                "[3] 🌀 Verificar el Portal Umbrío (Playit)\n"
                "[4] 🔮 Consultar los Augurios (RAM/CPU)\n"
                "[0] 🕯️  Sellar Todo y Apagar de Forma Segura",
                title="⚙️🩸 Sala de Control — Engranajes Arcanos", style="bold magenta",
                border_style="bright_magenta",
            ))
        else:
            print("\n[1] ENCENDER LOS ENGRANAJES\n[2] Ajustes Avanzados\n[3] Verificar el Portal Umbrío\n"
                  "[4] Consultar los Augurios\n[0] Sellar Todo y Apagar")

    # -- opción 1 --------------------------------------------------------
    def _start_server_flow(self) -> None:
        software = self.cfg.active_software
        mc_version = self.cfg.active_mc_version
        if not software or not mc_version:
            log("[!] No hay software/versión configurados. Ve a Ajustes Avanzados.", "red")
            return

        if not self.engines.has_jar(software, mc_version):
            log(f"[!] No se encontró un .jar en el slot {software}-{mc_version}. "
                f"Colócalo en {self.engines.engine_slot(software, mc_version)}", "red")
            return

        self.engines.switch_to(software, mc_version)

        java_version = SOFTWARE_JAVA_REQUIREMENT.get(software, "21")
        java_bin = self.java.ensure_installed(java_version)

        PortGuardian.ensure_free(MC_PORT)
        self.playit.ensure_running()  # túnel independiente, vida propia

        snap = HardwareInspector.snapshot()
        xms, xmx = HardwareInspector.java_memory_flags(snap["total_ram_gb"])

        jar_path = self.engines.active_jar()
        self.mc_process = MinecraftProcess(java_bin, jar_path, xms, xmx, ACTIVE_DIR)
        self.mc_process.start()

        ip = self.playit.fetch_status_ip()
        self.notifier.send_server_online(ip, software, mc_version)

        if self.cfg.discord_bot_token and self.cfg.discord_console_channel_id:
            self.bot = ConsoleBridgeBot(
                self.cfg.discord_bot_token,
                int(self.cfg.discord_console_channel_id),
                self.mc_process,
            )
            self.bot.run_in_background()

        threading.Thread(target=self._periodic_report_loop, daemon=True).start()
        self._console_input_loop()

    def _periodic_report_loop(self, interval: int = 300) -> None:
        while self.mc_process and self.mc_process.is_alive():
            snap = HardwareInspector.snapshot()
            self.notifier.send_status_report(snap)
            time.sleep(interval)

    def _console_input_loop(self) -> None:
        log("[i] Escribe comandos para la consola de Minecraft. Usa '/stop' para apagar.", "cyan")
        while self.mc_process and self.mc_process.is_alive():
            try:
                cmd = input()
            except (EOFError, KeyboardInterrupt):
                cmd = "/stop"
            if cmd.strip() in ("/stop", "stop"):
                self._shutdown_minecraft_and_backup()
                break
            self.mc_process.send_command(cmd)

    # -- opción 2 --------------------------------------------------------
    def _advanced_settings(self) -> None:
        print("\nSoftware disponible:", ", ".join(SOFTWARE_JAVA_REQUIREMENT.keys()))
        new_soft = input("Nuevo software (enter para mantener): ").strip().lower()
        new_ver = input("Nueva versión de Minecraft (enter para mantener): ").strip()

        if new_soft:
            self.cfg.active_software = new_soft
        if new_ver:
            self.cfg.active_mc_version = new_ver
        self.cfg.save()
        log("[✓] Configuración de software actualizada.", "green")

    # -- apagado del servidor MC + backup ---------------------------------
    def _shutdown_minecraft_and_backup(self) -> None:
        if self.mc_process:
            self.mc_process.graceful_shutdown()

        backup_mgr = BackupManager(ACTIVE_DIR, self.cfg.rclone_remote, self.cfg.rclone_remote_path)
        confirmed = backup_mgr.upload_with_lock(notifier=self.notifier)
        if not confirmed:
            log("[!] El respaldo no se confirmó; revisa la conexión antes de cerrar la VM.", "red")

    # -- opción 0: apagado total y seguro ---------------------------------
    def _safe_full_shutdown(self) -> None:
        log("[…] 🕯️ Iniciando el ritual de cierre seguro…", "cyan")
        if self.mc_process and self.mc_process.is_alive():
            self._shutdown_minecraft_and_backup()
        log("[✓] 📖 Todo ha sido sellado. El Portal Umbrío permanece abierto de forma independiente.", "green")
        log("[i] Puedes cerrar el Codespace o cerrar el Portal manualmente desde el menú si lo deseas.", "cyan")


# ---------------------------------------------------------------------------
# PUNTO DE ENTRADA
# ---------------------------------------------------------------------------
def _handle_sigterm(signum, frame):
    log("\n[!] Señal de terminación recibida. Intentando apagado seguro…", "yellow")
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        LauncherApp().run()
    except KeyboardInterrupt:
        log("\n[!] Interrumpido por el usuario. Usa la opción [0] la próxima vez para un cierre limpio.", "yellow")
        sys.exit(0)
    except Exception as exc:  # noqa: BLE001
        log(f"[FATAL] Error no controlado: {exc}", "bold red")
        raise
