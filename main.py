import tkinter as tk
from tkinter import ttk, messagebox, simpledialog
import subprocess
import threading
import os
import json
import time
import socket
import hashlib
import psutil
import urllib.request
import ctypes
import sys
import shutil
import platform
from datetime import datetime
from pathlib import Path

try:
    import pystray
    from PIL import Image, ImageDraw
    TRAY_AVAILABLE = True
except Exception:
    TRAY_AVAILABLE = False

try:
    import winreg
    WINREG_AVAILABLE = True
except Exception:
    WINREG_AVAILABLE = False

from onvif_server import ONVIFServer
from activation import (
    TRIAL_DAYS, compute_hwid, build_request_code,
    validate_activation_code,
    SMTP_HOST, SMTP_PORT, SMTP_USE_SSL, SMTP_USER, SMTP_PASSWORD,
    SMTP_FROM_NAME, LICENSE_EMAIL, LICENSE_SUBJECT,
    load_license_state, save_license_state,
)
from mailer import send_email

# ---------------------------------------------------------------------------
# Пути
# ---------------------------------------------------------------------------
IS_FROZEN = bool(getattr(sys, "frozen", False))
if IS_FROZEN:
    APP_DIR = Path(sys.executable).resolve().parent
    RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))
else:
    APP_DIR = Path(__file__).resolve().parent
    RESOURCE_DIR = APP_DIR

CONFIG_FILE = APP_DIR / "config.json"
MEDIAMTX_CONFIG = APP_DIR / "mediamtx.yml"
BIN_DIR = APP_DIR / "bin"


def get_binary_path(filename):
    BIN_DIR.mkdir(parents=True, exist_ok=True)
    dest = BIN_DIR / filename
    src = RESOURCE_DIR / filename
    if not dest.exists() and src.exists():
        try:
            shutil.copy2(src, dest)
        except Exception as e:
            print(f"Не удалось скопировать {filename}: {e}")
            return src
    return dest


FFMPEG = get_binary_path("ffmpeg.exe")
MEDIAMTX = get_binary_path("mediamtx.exe")

AUTOSTART_REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_REG_NAME = "ScreenToNVR"

WATCHDOG_INTERVAL = 2.0
FFMPEG_RESTART_DELAY = 1.5
MEDIAMTX_RESTART_DELAY = 2.0

ENCODER_CANDIDATES = ("h264_nvenc", "h264_qsv", "h264_amf", "libx264")
CAPTURE_SOURCES = ("auto", "gdigrab", "ddagrab")
VIDEO_CODECS = ("auto", "nvenc", "qsv", "amf", "libx264")

CODEC_LABEL_TO_FFMPEG = {
    "nvenc": "h264_nvenc",
    "qsv": "h264_qsv",
    "amf": "h264_amf",
    "libx264": "libx264",
}


def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


def is_windows_10_or_newer():
    try:
        return sys.getwindowsversion().major >= 10
    except Exception:
        return False


def is_admin():
    try:
        return ctypes.windll.shell32.IsUserAnAdmin() != 0
    except Exception:
        return False


def get_screen_resolution():
    try:
        user32 = ctypes.windll.user32

        class RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_ulong),
                        ("rcMonitor", RECT), ("rcWork", RECT),
                        ("dwFlags", ctypes.c_ulong)]

        MONITORINFOF_PRIMARY = 0x1
        monitors = []

        MonitorEnumProc = ctypes.WINFUNCTYPE(
            ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong,
            ctypes.POINTER(RECT), ctypes.c_double
        )

        def _enum(hMonitor, hdcMonitor, lprcMonitor, dwData):
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if user32.GetMonitorInfoW(hMonitor, ctypes.byref(mi)):
                monitors.append(mi)
            return 1

        user32.EnumDisplayMonitors(0, 0, MonitorEnumProc(_enum), 0)
        if monitors:
            primary = next(
                (m for m in monitors if m.dwFlags & MONITORINFOF_PRIMARY),
                monitors[0]
            )
            width = primary.rcMonitor.right - primary.rcMonitor.left
            height = primary.rcMonitor.bottom - primary.rcMonitor.top
            if width > 0 and height > 0:
                return f"{width}x{height}"
    except Exception:
        pass

    try:
        user32 = ctypes.windll.user32
        try:
            user32.SetProcessDPIAware()
        except Exception:
            pass
        try:
            dpi = user32.GetDpiForSystem()
            width = user32.GetSystemMetricsForDpi(0, dpi)
            height = user32.GetSystemMetricsForDpi(1, dpi)
        except Exception:
            width = user32.GetSystemMetrics(0)
            height = user32.GetSystemMetrics(1)
        if width > 0 and height > 0:
            return f"{width}x{height}"
    except Exception:
        pass
    return "1920x1080"


def is_port_in_use(port, host="127.0.0.1"):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex((host, int(port))) == 0


def write_mediamtx_config(rtsp_port):
    config = f"""logLevel: warn
rtsp: yes
rtspAddress: :{int(rtsp_port)}
rtspTransports: [tcp]
api: yes
apiAddress: 127.0.0.1:9997
paths:
  all:
"""
    MEDIAMTX_CONFIG.write_text(config, encoding="utf-8")


def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def detect_available_encoders(ffmpeg_path) -> set:
    result = set()
    if not Path(ffmpeg_path).exists():
        return result
    try:
        proc = subprocess.run(
            [str(ffmpeg_path), "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        for enc in ENCODER_CANDIDATES:
            if enc in out:
                result.add(enc)
    except Exception:
        pass
    return result


def detect_ddagrab(ffmpeg_path) -> bool:
    if not is_windows_10_or_newer() or not Path(ffmpeg_path).exists():
        return False
    try:
        proc = subprocess.run(
            [str(ffmpeg_path), "-hide_banner", "-filters"],
            capture_output=True, text=True, timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        return "ddagrab" in out
    except Exception:
        return False


def find_pythonw() -> str:
    if IS_FROZEN:
        return str(Path(sys.executable).resolve())
    exe = Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    if candidate.exists():
        return str(candidate)
    return str(exe)


def build_autostart_command() -> str:
    if IS_FROZEN:
        return f'"{find_pythonw()}" --autostart'
    pythonw = find_pythonw()
    script = str(Path(__file__).resolve())
    return f'"{pythonw}" "{script}" --autostart'


def set_autostart(enabled: bool):
    if not WINREG_AVAILABLE:
        return False, "Модуль winreg недоступен (не Windows?)"
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_KEY, 0,
                             winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE)
        try:
            if enabled:
                winreg.SetValueEx(key, AUTOSTART_REG_NAME, 0, winreg.REG_SZ,
                                  build_autostart_command())
            else:
                try:
                    winreg.DeleteValue(key, AUTOSTART_REG_NAME)
                except FileNotFoundError:
                    pass
        finally:
            winreg.CloseKey(key)
        return True, None
    except Exception as e:
        return False, str(e)


def get_autostart() -> bool:
    if not WINREG_AVAILABLE:
        return False
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_REG_KEY, 0,
                             winreg.KEY_QUERY_VALUE)
        try:
            value, _ = winreg.QueryValueEx(key, AUTOSTART_REG_NAME)
            return bool(value)
        finally:
            winreg.CloseKey(key)
    except FileNotFoundError:
        return False
    except Exception:
        return False


def _decode_console_output(data: bytes) -> str:
    if not data:
        return ""
    for enc in ("oem", "cp866", "cp1251", "utf-8"):
        try:
            return data.decode(enc, errors="strict")
        except Exception:
            continue
    return data.decode("cp1251", errors="replace")


def add_firewall_rule(rule_name: str, port: int, protocol: str = "TCP"):
    if not sys.platform.startswith("win"):
        return False, "Не Windows"
    cmd = [
        "netsh", "advfirewall", "firewall", "add", "rule",
        f"name={rule_name}",
        "dir=in", "action=allow",
        f"protocol={protocol}",
        f"localport={port}",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out_text = _decode_console_output(proc.stdout or b"")
        err_text = _decode_console_output(proc.stderr or b"")
        if proc.returncode == 0:
            return True, (out_text.strip() or "OK")
        return False, (err_text.strip() or out_text.strip() or f"Код возврата {proc.returncode}")
    except Exception as e:
        return False, str(e)


def delete_firewall_rule(rule_name: str):
    """Удаляет правило брандмауэра по имени. Возвращает (ok, msg)."""
    if not sys.platform.startswith("win"):
        return False, "Не Windows"
    cmd = [
        "netsh", "advfirewall", "firewall", "delete", "rule",
        f"name={rule_name}",
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out_text = _decode_console_output(proc.stdout or b"")
        err_text = _decode_console_output(proc.stderr or b"")
        if proc.returncode == 0:
            return True, (out_text.strip() or "OK")
        return False, (err_text.strip() or out_text.strip() or f"Код возврата {proc.returncode}")
    except Exception as e:
        return False, str(e)


class ScreenToNVRApp:
    def __init__(self, root, autostart_mode=False):
        self.root = root
        self.root.title("Захват экрана на NVR (HiWatch/Hikvision) — ONVIF")
        self.root.geometry("700x790")
        self.root.minsize(650, 700)

        self.autostart_mode = autostart_mode
        self.tray_icon = None
        self._password_dialog_open = False
        self._settings_window = None
        self._suppress_unmap = False
        self._ui_unlocked = False

        self._hardware_detected = False
        self._available_encoders = set()
        self._ddagrab_ok = False

        self.local_ip = tk.StringVar(value=get_local_ip())
        self.local_port = tk.StringVar(value="554")
        self.stream_path = tk.StringVar(value="live")

        self.bitrate = tk.StringVar(value="500")
        self.fps = tk.StringVar(value="15")
        self.capture_res = tk.StringVar(value=get_screen_resolution())
        self.target_width = tk.StringVar(value="1280")
        self.show_timestamp = tk.BooleanVar(value=True)
        self.capture_source = tk.StringVar(value="auto")
        self.video_codec = tk.StringVar(value="auto")
        self.onvif_debug = tk.BooleanVar(value=False)

        self.onvif_enabled = tk.BooleanVar(value=True)
        self.onvif_port = tk.StringVar(value="8000")
        self.camera_name = tk.StringVar(value="Screen Camera")
        self.onvif_user = tk.StringVar(value="admin")
        self.onvif_password = tk.StringVar(value="12345")

        self.autostart_enabled = tk.BooleanVar(value=False)
        self.access_password_hash = tk.StringVar(value="")

        # Лицензирование
        self.license_hwid = tk.StringVar(value="")
        self.license_code = tk.StringVar(value="")
        self.license_activated = tk.BooleanVar(value=False)
        self.license_activated_at = tk.StringVar(value="")
        self.first_run_date = tk.StringVar(value="")

        # Порты, для которых уже были созданы правила брандмауэра (для удаления при смене)
        self.fw_rule_onvif_port = tk.StringVar(value="")
        self.fw_rule_rtsp_port = tk.StringVar(value="")

        self.var_bitrate = tk.StringVar(value="0 kbits/s")
        self.var_size = tk.StringVar(value="0 MB")
        self.var_uptime = tk.StringVar(value="00:00:00")
        self.var_onvif_status = tk.StringVar(value="Остановлено")

        self.is_running = False
        self.monitor_thread = None
        self.timer_thread = None
        self.watchdog_thread = None
        self.last_bytes_received = 0
        self.last_update_time = time.time()
        self.start_stream_time = 0
        self.elapsed_seconds = 0

        self.active_bitrate = ""
        self.active_fps = ""
        self.active_capture_res = ""
        self.active_target_width = ""

        self.ffmpeg_process = None
        self.mediamtx_process = None
        self.onvif_server = None
        self.closing = False
        self._restarting_ffmpeg = False
        self._restarting_mediamtx = False

        self.create_widgets()
        self.load_settings()
        self.refresh_local_ip()

        # Инициализация лицензии (после загрузки настроек)
        self._init_license()

        self._setup_tray()
        self._setup_context_menus()
        self._start_hardware_detection()

        self.root.bind("<Unmap>", self._on_window_unmap)

        if self.autostart_mode:
            self.root.withdraw()
            self.root.after(500, self.start_stream)
        else:
            if self._has_access_password():
                self.root.withdraw()
                self.root.after(300, self._unlock_ui_on_start)
            else:
                self.root.deiconify()
                self._ui_unlocked = True
                self.root.after(800, self._show_trial_warning)

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    # ---------- Лицензирование ----------

    def _init_license(self):
        """Инициализация состояния лицензии при старте (из скрытого хранилища)."""
        self.license_hwid.set(compute_hwid())

        st = load_license_state()
        self.first_run_date.set(st.get("first_run_date", ""))
        self.license_code.set(st.get("code", ""))
        self.license_activated_at.set(st.get("activated_at", ""))
        self.license_activated.set(bool(st.get("activated", False)))

        # Сохраняем состояние (на случай, если дата первого запуска была только что создана)
        save_license_state({
            "activated": self.license_activated.get(),
            "code": self.license_code.get(),
            "first_run_date": self.first_run_date.get(),
            "activated_at": self.license_activated_at.get(),
        })

        if self.license_activated.get():
            self.log("Лицензия активна.")
        else:
            self.log("Программа не активирована — работает ознакомительный период.")

    def _trial_days_left(self) -> int:
        """Сколько дней триала осталось (может быть <= 0)."""
        try:
            start = datetime.strptime(self.first_run_date.get(), "%Y-%m-%d").date()
        except Exception:
            start = datetime.now().date()
        elapsed = (datetime.now().date() - start).days
        return TRIAL_DAYS - elapsed

    def _license_valid(self) -> bool:
        """True, если программа активирована ИЛИ триал ещё не истёк."""
        if self.license_activated.get():
            return True
        return self._trial_days_left() > 0

    def _show_trial_warning(self):
        """Окно-предупреждение при каждом запуске (если не активировано)."""
        if self.license_activated.get():
            return
        left = self._trial_days_left()
        if left > 0:
            text = (f"Ознакомительный период: осталось {left} дн.\n\n"
                    f"После окончания срока программа перестанет запускать захват.\n"
                    f"Активируйте программу в окне «Настройки» → «🔑 Активировать».")
            messagebox.showinfo("Ознакомительный период", text, parent=self.root)
        else:
            text = ("Ознакомительный период истёк.\n\n"
                    "Для продолжения работы активируйте программу:\n"
                    "«Настройки» → «🔑 Активировать».")
            messagebox.showwarning("Требуется активация", text, parent=self.root)

    def _open_activation_dialog(self):
        """Диалог активации: e-mail, отправка запроса, ввод кода, HWID внизу."""
        if self.license_activated.get():
            messagebox.showinfo("Активация", "Программа уже активирована.", parent=self.root)
            return

        win = tk.Toplevel(self.root)
        win.title("Активация программы")
        win.geometry("660x340")
        win.resizable(False, False)
        win.transient(self.root)
        win.grab_set()

        hwid = self.license_hwid.get().strip()
        if not hwid:
            hwid = compute_hwid()
            self.license_hwid.set(hwid)
        req_code = build_request_code(hwid)

        ttk.Label(win, text="1. Укажите e-mail и отправьте запрос разработчику:",
                  font=("Arial", 10, "bold")).pack(anchor="w", padx=12, pady=(12, 2))

        ttk.Label(win, text="Ваш e-mail (для ответа):").pack(anchor="w", padx=12, pady=(6, 2))
        email_var = tk.StringVar()
        ttk.Entry(win, textvariable=email_var, width=50).pack(anchor="w", padx=12)

        send_btn = ttk.Button(win, text="Отправить запрос на e-mail")
        send_btn.pack(anchor="w", padx=12, pady=6)

        status_lbl = ttk.Label(win, text="", foreground="gray")
        status_lbl.pack(anchor="w", padx=12)

        def do_send():
            user_email = email_var.get().strip()
            if not user_email or "@" not in user_email:
                messagebox.showwarning("E-mail", "Укажите корректный e-mail для ответа.", parent=win)
                return

            send_btn.configure(state=tk.DISABLED)
            status_lbl.configure(text="Отправка письма…", foreground="orange")

            body = (
                f"Код запроса активации:\n{req_code}\n\n"
                f"Мой e-mail для ответа: {user_email}\n"
                f"Компьютер: {platform.node()}\n"
                f"ОС: {platform.platform()}\n"
            )

            def worker():
                try:
                    send_email(
                        smtp_host=SMTP_HOST,
                        smtp_port=SMTP_PORT,
                        use_ssl=SMTP_USE_SSL,
                        username=SMTP_USER,
                        password=SMTP_PASSWORD,
                        from_addr=SMTP_USER,
                        to_addr=LICENSE_EMAIL,
                        subject=LICENSE_SUBJECT,
                        body=body,
                        from_name=SMTP_FROM_NAME,
                    )
                    self.root.after(0, lambda: status_lbl.configure(
                        text="✔ Письмо отправлено. Ожидайте ответа.", foreground="green"))
                except Exception as e:
                    err = str(e)
                    self.root.after(0, lambda: status_lbl.configure(
                        text=f"✘ Ошибка отправки: {err}", foreground="red"))
                finally:
                    self.root.after(0, lambda: send_btn.configure(state=tk.NORMAL))

            threading.Thread(target=worker, daemon=True).start()

        send_btn.configure(command=do_send)

        ttk.Separator(win).pack(fill=tk.X, padx=12, pady=8)

        ttk.Label(win, text="2. Введите полученный код активации:",
                  font=("Arial", 10, "bold")).pack(anchor="w", padx=12, pady=(4, 2))
        act_var = tk.StringVar()
        ttk.Entry(win, textvariable=act_var, width=90).pack(padx=12, fill=tk.X)

        def activate():
            code = act_var.get().strip()
            if validate_activation_code(code, self.license_hwid.get()):
                self.license_code.set(code)
                self.license_activated.set(True)
                self.license_activated_at.set(time.strftime("%Y-%m-%d %H:%M:%S"))
                self.save_settings()
                save_license_state({
                    "activated": True,
                    "code": self.license_code.get(),
                    "first_run_date": self.first_run_date.get(),
                    "activated_at": self.license_activated_at.get(),
                })
                self.log("Программа успешно активирована.")
                messagebox.showinfo("Активация", "Программа активирована. Спасибо!", parent=win)
                win.destroy()
            else:
                messagebox.showerror("Активация",
                                     "Код активации неверен или не соответствует этому компьютеру.",
                                     parent=win)

        ttk.Button(win, text="Активировать", command=activate).pack(anchor="w", padx=12, pady=10)

        ttk.Label(win, text=f"HWID: {hwid}", foreground="gray").pack(
            anchor="w", padx=12, pady=(4, 10))

    # ---------- Обнаружение железа ----------

    def _start_hardware_detection(self):
        def _run():
            encs = detect_available_encoders(FFMPEG)
            dd = detect_ddagrab(FFMPEG)
            self._available_encoders = encs
            self._ddagrab_ok = dd
            self._hardware_detected = True
            self.log(f"Обнаружено: ddagrab={dd}, encoders={sorted(encs) or 'только libx264'}")
            try:
                self.root.after(0, self._update_hw_info_label)
            except Exception:
                pass
        threading.Thread(target=_run, daemon=True).start()

    def _update_hw_info_label(self):
        try:
            if not hasattr(self, "hw_info_lbl"):
                return
            if not self._hardware_detected:
                text = "Определение доступного железа…"
            else:
                encs = ", ".join(sorted(self._available_encoders)) or "libx264"
                dd = "ddagrab" if self._ddagrab_ok else "только gdigrab"
                text = f"Обнаружено: {dd}; энкодеры: {encs}"
            self.hw_info_lbl.configure(text=text)
        except Exception:
            pass

    def _resolve_source_and_encoder(self):
        source_pref = (self.capture_source.get() or "auto").strip().lower()
        encoder_pref = (self.video_codec.get() or "auto").strip().lower()

        if source_pref == "auto":
            source = "ddagrab" if self._ddagrab_ok else "gdigrab"
        elif source_pref == "ddagrab":
            if self._ddagrab_ok:
                source = "ddagrab"
            else:
                self.log("ddagrab недоступен — используется gdigrab")
                source = "gdigrab"
        else:
            source = "gdigrab"

        if encoder_pref == "auto":
            encoder = "libx264"
            for cand in ("h264_nvenc", "h264_qsv", "h264_amf"):
                if cand in self._available_encoders:
                    encoder = cand
                    break
        else:
            requested = CODEC_LABEL_TO_FFMPEG.get(encoder_pref)
            if requested == "libx264":
                encoder = "libx264"
            elif requested and requested in self._available_encoders:
                encoder = requested
            else:
                self.log(f"Энкодер {encoder_pref} недоступен — используется libx264")
                encoder = "libx264"

        return source, encoder

    # ---------- Сворачивание в трей ----------

    def _on_window_unmap(self, event):
        if event.widget is not self.root:
            return
        if self._suppress_unmap:
            return
        try:
            state = self.root.state()
        except Exception:
            return
        if state != "iconic":
            return

        self._suppress_unmap = True
        try:
            self._close_settings_window()
            self._ui_unlocked = False
            self.root.withdraw()
        finally:
            self._suppress_unmap = False
        if self.tray_icon:
            self.log("Окно свёрнуто в трей.")

    def _close_settings_window(self):
        win = self._settings_window
        if win is not None:
            try:
                win.grab_release()
            except Exception:
                pass
            try:
                win.destroy()
            except Exception:
                pass
            self._settings_window = None

    # ---------- Контекстные меню и буфер обмена ----------

    def _setup_context_menus(self):
        self._entry_menu = tk.Menu(self.root, tearoff=0)
        self._entry_menu.add_command(label="Копировать", command=self._copy_from_focus)
        self._entry_menu.add_command(label="Выделить всё", command=self._select_all_focus)
        self._entry_menu.add_separator()
        self._entry_menu.add_command(label="Вставить", command=self._paste_to_focus)

        self._text_menu = tk.Menu(self.root, tearoff=0)
        self._text_menu.add_command(label="Копировать", command=self._copy_from_focus)
        self._text_menu.add_command(label="Выделить всё", command=self._select_all_focus)
        self._text_menu.add_separator()
        self._text_menu.add_command(label="Вставить", command=self._paste_to_focus)

        # Правый клик — для всех Entry/Text во всех окнах
        self.root.bind_all("<Button-3>", self._global_right_click, add="+")

        # Горячие клавиши буфера обмена для всех Entry/Text во всех окнах
        for cls in ("TEntry", "Entry", "Text"):
            self.root.bind_class(cls, "<Control-c>", lambda e: self._copy_from_focus())
            self.root.bind_class(cls, "<Control-C>", lambda e: self._copy_from_focus())
            self.root.bind_class(cls, "<Control-v>", lambda e: self._paste_to_focus())
            self.root.bind_class(cls, "<Control-V>", lambda e: self._paste_to_focus())
            self.root.bind_class(cls, "<Control-x>", lambda e: self._cut_from_focus())
            self.root.bind_class(cls, "<Control-X>", lambda e: self._cut_from_focus())
            self.root.bind_class(cls, "<Control-a>", lambda e: self._select_all_focus())
            self.root.bind_class(cls, "<Control-A>", lambda e: self._select_all_focus())

    def _global_right_click(self, event):
        w = event.widget
        try:
            w.focus_set()
        except Exception:
            pass
        try:
            if isinstance(w, tk.Text):
                self._text_menu.tk_popup(event.x_root, event.y_root)
            else:
                try:
                    state = str(w.cget("state"))
                except Exception:
                    state = "normal"
                self._entry_menu.entryconfigure(
                    "Вставить",
                    state=("normal" if state != "readonly" else "disabled")
                )
                self._entry_menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                self._entry_menu.grab_release()
                self._text_menu.grab_release()
            except Exception:
                pass
        return "break"

    def _copy_from_focus(self):
        w = self.root.focus_get()
        if w is None:
            return
        try:
            if isinstance(w, tk.Text):
                sel = w.get("sel.first", "sel.last")
                self.root.clipboard_clear()
                self.root.clipboard_append(sel)
            else:
                sel = w.selection_get()
                self.root.clipboard_clear()
                self.root.clipboard_append(sel)
        except Exception:
            pass

    def _cut_from_focus(self):
        w = self.root.focus_get()
        if w is None:
            return
        try:
            if isinstance(w, tk.Text):
                sel = w.get("sel.first", "sel.last")
                self.root.clipboard_clear()
                self.root.clipboard_append(sel)
                w.delete("sel.first", "sel.last")
            else:
                try:
                    if str(w.cget("state")) == "readonly":
                        return
                except Exception:
                    pass
                sel = w.selection_get()
                self.root.clipboard_clear()
                self.root.clipboard_append(sel)
                w.delete("sel.first", "sel.last")
        except Exception:
            pass

    def _select_all_focus(self):
        w = self.root.focus_get()
        if w is None:
            return
        try:
            if isinstance(w, tk.Text):
                w.tag_add("sel", "1.0", "end-1c")
            else:
                w.selection_range(0, tk.END)
                w.icursor(tk.END)
        except Exception:
            pass
        return "break"

    def _paste_to_focus(self):
        w = self.root.focus_get()
        if w is None:
            return
        try:
            data = self.root.clipboard_get()
        except Exception:
            return
        try:
            if isinstance(w, tk.Text):
                w.insert("insert", data)
            else:
                try:
                    if str(w.cget("state")) == "readonly":
                        return
                except Exception:
                    pass
                try:
                    w.delete("sel.first", "sel.last")
                except Exception:
                    pass
                w.insert(tk.INSERT, data)
        except Exception:
            pass

    # ---------- UI ----------

    def create_widgets(self):
        top = ttk.Frame(self.root, padding=10)
        top.pack(fill=tk.X)
        ttk.Button(top, text="⚙️ Настройки", command=self._on_settings_button).pack(side=tk.LEFT)
        self.lbl_status = ttk.Label(top, text="Статус: Остановлено", foreground="red")
        self.lbl_status.pack(side=tk.LEFT, padx=20)

        stats = ttk.LabelFrame(self.root, text="Статистика потока", padding=10)
        stats.pack(fill=tk.X, padx=10, pady=5)
        ttk.Label(stats, text="Текущий битрейт:").grid(row=0, column=0, sticky=tk.W, padx=5)
        ttk.Label(stats, textvariable=self.var_bitrate, font=("Arial", 10, "bold"), foreground="blue").grid(row=0, column=1, sticky=tk.W)
        ttk.Label(stats, text="Передано данных:").grid(row=0, column=2, sticky=tk.W, padx=20)
        ttk.Label(stats, textvariable=self.var_size, font=("Arial", 10, "bold"), foreground="blue").grid(row=0, column=3, sticky=tk.W)
        ttk.Label(stats, text="Время трансляции:").grid(row=1, column=0, sticky=tk.W, padx=5, pady=(5, 0))
        ttk.Label(stats, textvariable=self.var_uptime, font=("Arial", 10, "bold"), foreground="green").grid(row=1, column=1, sticky=tk.W, pady=(5, 0))

        links = ttk.LabelFrame(self.root, text="Адреса виртуальной IP-камеры", padding=10)
        links.pack(fill=tk.X, padx=10, pady=5)
        self.lbl_nvr_ip = self._readonly_entry(links, "IP-адрес компьютера:", 0)
        self.lbl_onvif_port = self._readonly_entry(links, "Порт ONVIF:", 1)
        self.lbl_rtsp_port = self._readonly_entry(links, "Порт видеопотока RTSP:", 2)
        self.lbl_stream_url = self._readonly_entry(links, "Адрес видеопотока:", 3)
        self.lbl_onvif_url = self._readonly_entry(links, "Адрес ONVIF:", 4)
        ttk.Button(links, text="Копировать RTSP URL", command=self.copy_url).grid(row=5, column=1, sticky=tk.E, pady=4)
        ttk.Label(links, text="Добавление: ONVIF → поиск камеры либо ручной ввод IP/порта/логина/пароля.",
                  foreground="blue", wraplength=620).grid(row=6, column=0, columnspan=2, sticky=tk.W, pady=5)

        onvif = ttk.LabelFrame(self.root, text="Служба ONVIF", padding=10)
        onvif.pack(fill=tk.X, padx=10, pady=5)
        ttk.Label(onvif, text="Состояние:").grid(row=0, column=0, sticky=tk.W)
        ttk.Label(onvif, textvariable=self.var_onvif_status, foreground="green").grid(row=0, column=1, sticky=tk.W)
        ttk.Label(onvif, text="Обнаружение:").grid(row=1, column=0, sticky=tk.W, pady=3)
        ttk.Label(onvif, text="WS-Discovery UDP 3702", foreground="gray").grid(row=1, column=1, sticky=tk.W)
        ttk.Label(onvif, text="Проверка:").grid(row=2, column=0, sticky=tk.W)
        ttk.Button(onvif, text="Проверить ONVIF", command=self.test_onvif).grid(row=2, column=1, sticky=tk.W)

        controls = ttk.Frame(self.root)
        controls.pack(fill=tk.X, padx=10, pady=10)
        self.btn_start = ttk.Button(controls, text="▶️ Запустить захват", command=self.start_stream)
        self.btn_start.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=5)
        self.btn_stop = ttk.Button(controls, text="⏹️ Остановить", command=self.stop_stream, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, expand=True, fill=tk.X, padx=5)

        log_frame = ttk.LabelFrame(self.root, text="Лог", padding=5)
        log_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)
        self.log_text = tk.Text(log_frame, height=8, state=tk.DISABLED)
        self.log_text.pack(fill=tk.BOTH, expand=True)
        self.update_generated_links()

    def _readonly_entry(self, parent, label, row):
        ttk.Label(parent, text=label).grid(row=row, column=0, sticky=tk.W, pady=2)
        entry = ttk.Entry(parent, width=54, state="readonly")
        entry.grid(row=row, column=1, sticky=tk.W, pady=2)
        return entry

    def _set_entry(self, entry, value):
        entry.configure(state="normal")
        entry.delete(0, tk.END)
        entry.insert(0, value)
        entry.configure(state="readonly")

    def open_settings_window(self):
        if self._settings_window is not None:
            try:
                self._settings_window.deiconify()
                self._settings_window.lift()
                self._settings_window.focus_force()
                return
            except Exception:
                self._settings_window = None

        win = tk.Toplevel(self.root)
        win.title("Настройки")
        win.resizable(True, True)
        self._settings_window = win

        def _on_destroy(_e=None):
            if self._settings_window is win:
                self._settings_window = None
        win.bind("<Destroy>", _on_destroy)

        outer = ttk.Frame(win)
        outer.pack(fill=tk.BOTH, expand=True)

        canvas = tk.Canvas(outer, highlightthickness=0)
        vscroll = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vscroll.set)
        vscroll.pack(side=tk.RIGHT, fill=tk.Y)
        canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        frame = ttk.Frame(canvas, padding=12)
        canvas.create_window((0, 0), window=frame, anchor="nw")

        def _on_frame_configure(_event=None):
            canvas.configure(scrollregion=canvas.bbox("all"))
            try:
                canvas.itemconfigure(canvas.find_all()[0], width=canvas.winfo_width())
            except Exception:
                pass

        frame.bind("<Configure>", _on_frame_configure)
        canvas.bind("<Configure>", _on_frame_configure)

        def _on_mousewheel(event):
            canvas.yview_scroll(int(-event.delta / 120), "units")
        canvas.bind_all("<MouseWheel>", _on_mousewheel)
        win.bind("<Destroy>", lambda e: canvas.unbind_all("<MouseWheel>"))

        def field(label, var, row, show=None):
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky=tk.W, pady=3)
            ttk.Entry(frame, textvariable=var, width=27, show=show).grid(row=row, column=1, sticky=tk.W, pady=3)

        ttk.Label(frame, text="Сеть и RTSP", font=("Arial", 10, "bold")).grid(row=0, column=0, columnspan=2, sticky=tk.W)
        field("IP-адрес компьютера:", self.local_ip, 1)
        field("Порт RTSP-сервера:", self.local_port, 2)
        field("Путь потока:", self.stream_path, 3)
        ttk.Separator(frame).grid(row=4, column=0, columnspan=2, sticky="ew", pady=8)

        ttk.Label(frame, text="Параметры видео", font=("Arial", 10, "bold")).grid(row=5, column=0, columnspan=2, sticky=tk.W)
        field("Битрейт (kbps):", self.bitrate, 6)
        ttk.Label(frame, text="Рекомендуется 1500–4000 kbps для плавного потока без рывков.",
                  foreground="gray", wraplength=400).grid(row=7, column=0, columnspan=2, sticky=tk.W, pady=(0, 4))
        field("FPS:", self.fps, 8)
        field("Разрешение захвата (ШxВ):", self.capture_res, 9)
        field("Целевая ширина (px):", self.target_width, 10)

        ttk.Label(frame, text="Источник захвата:").grid(row=11, column=0, sticky=tk.W, pady=3)
        ttk.Combobox(frame, textvariable=self.capture_source,
                     values=CAPTURE_SOURCES, state="readonly",
                     width=24).grid(row=11, column=1, sticky=tk.W, pady=3)

        ttk.Label(frame, text="Кодек:").grid(row=12, column=0, sticky=tk.W, pady=3)
        ttk.Combobox(frame, textvariable=self.video_codec,
                     values=VIDEO_CODECS, state="readonly",
                     width=24).grid(row=12, column=1, sticky=tk.W, pady=3)

        self.hw_info_lbl = ttk.Label(frame, text="", foreground="gray", wraplength=420)
        self.hw_info_lbl.grid(row=13, column=0, columnspan=2, sticky=tk.W, pady=(2, 4))
        self._update_hw_info_label()

        ttk.Checkbutton(frame, text="Показывать текущее время на видео",
                        variable=self.show_timestamp).grid(row=14, column=0, columnspan=2, sticky=tk.W, pady=3)
        ttk.Separator(frame).grid(row=15, column=0, columnspan=2, sticky="ew", pady=8)

        ttk.Label(frame, text="ONVIF", font=("Arial", 10, "bold")).grid(row=16, column=0, columnspan=2, sticky=tk.W)
        ttk.Checkbutton(frame, text="Включить ONVIF", variable=self.onvif_enabled).grid(row=17, column=0, columnspan=2, sticky=tk.W)
        field("Порт ONVIF HTTP:", self.onvif_port, 18)
        field("Имя камеры:", self.camera_name, 19)
        field("Логин:", self.onvif_user, 20)
        field("Пароль ONVIF:", self.onvif_password, 21)

        ttk.Checkbutton(frame, text="Вести подробный лог ONVIF (диагностика)",
                        variable=self.onvif_debug).grid(row=22, column=0, columnspan=2, sticky=tk.W, pady=3)
        ttk.Button(frame, text="Открыть лог", command=self._open_onvif_log).grid(row=22, column=1, sticky=tk.E, pady=3)

        ttk.Label(frame, text="Для WS-Discovery разрешите UDP 3702 в брандмауэре Windows.",
                  foreground="gray", wraplength=420).grid(row=23, column=0, columnspan=2, sticky=tk.W, pady=4)
        ttk.Separator(frame).grid(row=24, column=0, columnspan=2, sticky="ew", pady=8)

        ttk.Label(frame, text="Система", font=("Arial", 10, "bold")).grid(row=25, column=0, columnspan=2, sticky=tk.W)
        ttk.Checkbutton(frame, text="Автозагрузка при включении компьютера (свёрнуто, сразу захват)",
                        variable=self.autostart_enabled).grid(row=26, column=0, columnspan=2, sticky=tk.W, pady=4)

        if not self.license_activated.get():
            ttk.Button(frame, text="🔑 Активировать",
                       command=self._open_activation_dialog).grid(row=26, column=1, sticky=tk.E, pady=4)

        if self.license_activated.get():
            lic_status = "Лицензия: активирована"
            lic_color = "green"
        else:
            left = max(0, self._trial_days_left())
            lic_status = f"Лицензия: триал, осталось {left} дн."
            lic_color = "orange"
        ttk.Label(frame, text=lic_status, foreground=lic_color).grid(
            row=27, column=0, columnspan=2, sticky=tk.W, pady=2)

        ttk.Label(frame, text="Пароль доступа к окну/настройкам:").grid(row=28, column=0, sticky=tk.W, pady=(6, 2))
        pwd_frame = ttk.Frame(frame)
        pwd_frame.grid(row=28, column=1, sticky=tk.W, pady=(6, 2))
        self.pwd_entry = ttk.Entry(pwd_frame, width=16, show="*")
        self.pwd_entry.pack(side=tk.LEFT)
        ttk.Button(pwd_frame, text="Задать", width=7,
                   command=self._set_access_password).pack(side=tk.LEFT, padx=3)
        ttk.Button(pwd_frame, text="Сбросить", width=8,
                   command=self._reset_access_password).pack(side=tk.LEFT)
        self.pwd_status_lbl = ttk.Label(frame, text="", foreground="gray")
        self.pwd_status_lbl.grid(row=29, column=0, columnspan=2, sticky=tk.W)
        self._update_pwd_status()

        btn_bar = ttk.Frame(win, padding=(12, 8))
        btn_bar.pack(fill=tk.X, side=tk.BOTTOM)

        def save():
            try:
                for name, value, low, high in [
                    ("RTSP-порт", self.local_port.get(), 1, 65535),
                    ("ONVIF-порт", self.onvif_port.get(), 1, 65535),
                    ("Битрейт", self.bitrate.get(), 64, 50000),
                    ("FPS", self.fps.get(), 1, 60),
                    ("Целевая ширина", self.target_width.get(), 160, 7680),
                ]:
                    n = int(value)
                    if not low <= n <= high:
                        raise ValueError(f"Недопустимое значение: {name}")
                if not self.local_ip.get().strip() or not self.stream_path.get().strip():
                    raise ValueError("IP и путь потока не должны быть пустыми")
            except Exception as e:
                messagebox.showerror("Проверка настроек", str(e), parent=win)
                return

            ok, err = set_autostart(self.autostart_enabled.get())
            if not ok:
                messagebox.showwarning("Автозагрузка",
                                       f"Не удалось изменить автозагрузку:\n{err}",
                                       parent=win)

            self.update_generated_links()
            self.save_settings()

            # --- Автоматическое создание правил брандмауэра с удалением старых ---
            fw_messages = []
            is_admin_flag = is_admin()

            rtsp_new_port = int(self.local_port.get())
            rtsp_old_port = self.fw_rule_rtsp_port.get()
            rtsp_changed = (rtsp_old_port and rtsp_old_port != str(rtsp_new_port))

            if rtsp_changed:
                ok_d, msg_d = delete_firewall_rule("ScreenToNVR RTSP")
                if ok_d:
                    fw_messages.append(f"✔ Старое правило RTSP (порт {rtsp_old_port}) удалено")
                else:
                    fw_messages.append(f"✘ Не удалось удалить старое правило RTSP: {msg_d}")

            ok_fw, msg_fw = add_firewall_rule("ScreenToNVR RTSP", rtsp_new_port)
            if ok_fw:
                fw_messages.append(f"✔ ScreenToNVR RTSP (порт {rtsp_new_port}): правило добавлено")
                self.fw_rule_rtsp_port.set(str(rtsp_new_port))
            else:
                fw_messages.append(f"✘ ScreenToNVR RTSP (порт {rtsp_new_port}): {msg_fw}")

            if self.onvif_enabled.get():
                onvif_new_port = int(self.onvif_port.get())
                onvif_old_port = self.fw_rule_onvif_port.get()
                onvif_changed = (onvif_old_port and onvif_old_port != str(onvif_new_port))

                if onvif_changed:
                    ok_d, msg_d = delete_firewall_rule("ScreenToNVR ONVIF")
                    if ok_d:
                        fw_messages.append(f"✔ Старое правило ONVIF (порт {onvif_old_port}) удалено")
                    else:
                        fw_messages.append(f"✘ Не удалось удалить старое правило ONVIF: {msg_d}")

                ok_fw, msg_fw = add_firewall_rule("ScreenToNVR ONVIF", onvif_new_port)
                if ok_fw:
                    fw_messages.append(f"✔ ScreenToNVR ONVIF (порт {onvif_new_port}): правило добавлено")
                    self.fw_rule_onvif_port.set(str(onvif_new_port))
                else:
                    fw_messages.append(f"✘ ScreenToNVR ONVIF (порт {onvif_new_port}): {msg_fw}")

            self.save_settings()

            if not is_admin_flag:
                header = (
                    "Внимание: программа запущена без прав администратора.\n"
                    "Правила брандмауэра не могут быть изменены.\n"
                    "Запустите программу от имени администратора, чтобы правила создались автоматически.\n\n"
                )
            else:
                header = "Результат работы с правилами брандмауэра:\n\n"
            msg = header + "\n".join(fw_messages)

            win.destroy()
            self.log("Настройки сохранены.")
            if fw_messages:
                self.log("Брандмауэр: " + "; ".join(fw_messages))
            messagebox.showinfo("Брандмауэр Windows", msg, parent=self.root)

            if self.is_running:
                self.log("Перезапуск видеопотока с новыми параметрами.")
                self.restart_all_services()

        ttk.Button(btn_bar, text="Сохранить", command=save).pack(side=tk.RIGHT)
        ttk.Button(btn_bar, text="Отмена", command=win.destroy).pack(side=tk.RIGHT, padx=(0, 8))

        win.update_idletasks()
        req_w = max(frame.winfo_reqwidth() + 30, 460)
        req_h = frame.winfo_reqheight() + btn_bar.winfo_reqheight() + 30

        screen_w = win.winfo_screenwidth()
        screen_h = win.winfo_screenheight()
        max_w = screen_w - 80
        max_h = screen_h - 120
        w = min(req_w, max_w)
        h = min(req_h, max_h)

        if self.root.state() == "normal":
            px, py = self.root.winfo_x(), self.root.winfo_y()
            pw, ph = self.root.winfo_width(), self.root.winfo_height()
        else:
            px = py = 0
            pw, ph = screen_w, screen_h
        x = max(0, px + (pw - w) // 2)
        y = max(0, py + (ph - h) // 2)
        win.geometry(f"{w}x{h}+{x}+{y}")

        win.grab_set()

    def _open_onvif_log(self):
        log_path = APP_DIR / "onvif_debug.log"
        if not log_path.exists():
            messagebox.showinfo("Лог ONVIF", "Файл лога ещё не создан. Включите диагностику и запустите захват.")
            return
        try:
            if sys.platform == "win32":
                os.startfile(str(log_path))
            else:
                subprocess.Popen(["xdg-open", str(log_path)])
        except Exception as e:
            messagebox.showerror("Ошибка", f"Не удалось открыть файл:\n{e}")

    def _has_access_password(self) -> bool:
        return bool(self.access_password_hash.get().strip())

    def _ask_password(self, title="Введите пароль") -> bool:
        if not self._has_access_password():
            return True
        if self._password_dialog_open:
            return False
        self._password_dialog_open = True

        dialog = tk.Toplevel(self.root)
        dialog.title(title)
        dialog.geometry("340x150")
        dialog.resizable(False, False)
        dialog.deiconify()
        dialog.lift()

        ttk.Label(dialog, text="Пароль:").pack(pady=(18, 6))
        pwd_var = tk.StringVar()
        entry = ttk.Entry(dialog, textvariable=pwd_var, show="*", width=30)
        entry.pack()
        entry.focus_set()

        result = {"ok": False}

        def ok():
            if hash_password(pwd_var.get()) == self.access_password_hash.get():
                result["ok"] = True
                dialog.destroy()
            else:
                messagebox.showerror("Неверный пароль", "Пароль неверен.", parent=dialog)
                pwd_var.set("")
                entry.focus_set()

        def cancel():
            dialog.destroy()

        btn_frame = ttk.Frame(dialog)
        btn_frame.pack(pady=14)
        ttk.Button(btn_frame, text="ОК", command=ok).pack(side=tk.LEFT, padx=6)
        ttk.Button(btn_frame, text="Отмена", command=cancel).pack(side=tk.LEFT, padx=6)

        dialog.bind("<Return>", lambda e: ok())
        dialog.bind("<Escape>", lambda e: cancel())
        dialog.protocol("WM_DELETE_WINDOW", cancel)

        dialog.update_idletasks()
        dialog.deiconify()
        try:
            dialog.wait_visibility()
        except Exception:
            pass
        try:
            dialog.grab_set()
        except Exception:
            pass
        try:
            dialog.focus_force()
            entry.focus_force()
        except Exception:
            pass

        try:
            dialog.update_idletasks()
            if self.root.state() == "normal":
                px, py = self.root.winfo_x(), self.root.winfo_y()
                pw, ph = self.root.winfo_width(), self.root.winfo_height()
            else:
                px, py = 0, 0
                pw, ph = dialog.winfo_screenwidth(), dialog.winfo_screenheight()
            dx = px + (pw - dialog.winfo_width()) // 2
            dy = py + (ph - dialog.winfo_height()) // 2
            dialog.geometry(f"+{max(0, dx)}+{max(0, dy)}")
        except Exception:
            pass

        self.root.wait_window(dialog)
        self._password_dialog_open = False
        return result["ok"]

    def _set_access_password(self):
        if self._has_access_password():
            if not self._ask_password("Текущий пароль"):
                return
        pwd = simpledialog.askstring("Новый пароль",
                                     "Введите новый пароль доступа:",
                                     show="*", parent=self.root)
        if pwd is None:
            return
        if not pwd.strip():
            messagebox.showwarning("Пароль", "Пустой пароль недопустим. Используйте «Сбросить».")
            return
        self.access_password_hash.set(hash_password(pwd))
        self.save_settings()
        self._update_pwd_status()
        self.log("Пароль доступа установлен.")

    def _reset_access_password(self):
        if not self._has_access_password():
            return
        if not self._ask_password("Текущий пароль"):
            return
        self.access_password_hash.set("")
        self.save_settings()
        self._update_pwd_status()
        self.log("Пароль доступа сброшен.")

    def _update_pwd_status(self):
        try:
            if self._has_access_password():
                self.pwd_status_lbl.configure(text="Пароль установлен", foreground="green")
            else:
                self.pwd_status_lbl.configure(text="Пароль не установлен (доступ свободный)", foreground="gray")
        except Exception:
            pass

    # ---------- Трей ----------

    def _setup_tray(self):
        if not TRAY_AVAILABLE:
            self.log("pystray/Pillow не установлены — иконка в трее недоступна. "
                     "Установите: pip install pystray pillow")
            return
        try:
            image = self._create_tray_image()
            menu = pystray.Menu(
                pystray.MenuItem("Настройки", self._tray_open_window, default=True),
            )
            self.tray_icon = pystray.Icon("ScreenToNVR", image, "ScreenToNVR", menu)
            threading.Thread(target=self.tray_icon.run, daemon=True).start()
        except Exception as e:
            self.log(f"Не удалось создать иконку в трее: {e}")
            self.tray_icon = None

    @staticmethod
    def _create_tray_image():
        img = Image.new("RGB", (64, 64), (30, 30, 30))
        d = ImageDraw.Draw(img)
        d.rectangle([6, 14, 57, 44], outline=(0, 200, 255), width=3)
        d.rectangle([18, 20, 45, 38], fill=(0, 200, 255))
        d.line([24, 50, 40, 50], fill=(0, 200, 255), width=3)
        d.line([32, 44, 32, 50], fill=(0, 200, 255), width=3)
        return img

    def _tray_open_window(self, icon=None, item=None):
        try:
            self.root.after_idle(self._show_main_window)
        except Exception:
            pass

    def _show_main_window(self):
        self.root.deiconify()
        self.root.lift()
        try:
            self.root.update_idletasks()
            self.root.focus_force()
        except Exception:
            pass

        if self._has_access_password() and not self._ui_unlocked:
            if not self._ask_password("Пароль для доступа"):
                self.root.withdraw()
                return
        self._ui_unlocked = True
        self._show_trial_warning()

    def _unlock_ui_on_start(self):
        self._show_main_window()

    def _on_settings_button(self):
        if self._has_access_password() and not self._ui_unlocked:
            if not self._ask_password("Пароль для настроек"):
                return
            self._ui_unlocked = True
        self.open_settings_window()

    def update_generated_links(self):
        ip = self.local_ip.get()
        self._set_entry(self.lbl_nvr_ip, ip)
        self._set_entry(self.lbl_onvif_port, self.onvif_port.get())
        self._set_entry(self.lbl_rtsp_port, self.local_port.get())
        self._set_entry(self.lbl_stream_url, f"rtsp://{ip}:{self.local_port.get()}/{self.stream_path.get()}")
        self._set_entry(self.lbl_onvif_url, f"http://{ip}:{self.onvif_port.get()}/onvif/device_service")

    def copy_url(self):
        url = f"rtsp://{self.local_ip.get()}:{self.local_port.get()}/{self.stream_path.get()}"
        self.root.clipboard_clear()
        self.root.clipboard_append(url)
        messagebox.showinfo("Скопировано", f"Ссылка скопирована:\n{url}")

    def log(self, message):
        def append():
            self.log_text.configure(state="normal")
            self.log_text.insert(tk.END, f"[{time.strftime('%H:%M:%S')}] {message}\n")
            self.log_text.see(tk.END)
            self.log_text.configure(state="disabled")
        if threading.current_thread() is threading.main_thread():
            append()
        else:
            try:
                self.root.after(0, append)
            except Exception:
                pass

    def _build_drawtext_filter(self):
        if not self.show_timestamp.get():
            return None
        for font in ("C:/Windows/Fonts/arialbd.ttf",
                     "C:/Windows/Fonts/arial.ttf",
                     "C:/Windows/Fonts/segoeui.ttf"):
            if Path(font).exists():
                ff = font.replace(":", "\\:")
                return (
                    f"drawtext=fontfile='{ff}':"
                    "text='%{localtime\\:%H\\\\\\:%M\\\\\\:%S}':"
                    "x=w-tw-20:y=h-th-20:fontsize=36:fontcolor=white:"
                    "box=1:boxcolor=black@0.5:boxborderw=10"
                )
        return None

    def _stream_dimensions(self):
        try:
            w = int(self.target_width.get())
        except Exception:
            w = 1280
        if w <= 0:
            w = 1280
        h = (w * 9 // 16) // 2 * 2
        if h <= 0:
            h = 720
        return w, h

    def start_stream(self):
        if not self._license_valid():
            self.log("ОШИБКА: ознакомительный период истёк. Требуется активация.")
            if not self.autostart_mode:
                messagebox.showwarning(
                    "Требуется активация",
                    "Ознакомительный период истёк.\n"
                    "Активируйте программу: «Настройки» → «🔑 Активировать».")
                self._open_activation_dialog()
            return

        if not FFMPEG.exists() or not MEDIAMTX.exists():
            self.log(f"ОШИБКА: не найдены ffmpeg.exe или mediamtx.exe. "
                     f"FFMPEG={FFMPEG}, MEDIAMTX={MEDIAMTX}")
            if not self.autostart_mode:
                messagebox.showerror("Ошибка",
                                     "Не найдены ffmpeg.exe и mediamtx.exe.\n"
                                     f"Искали по путям:\n{FFMPEG}\n{MEDIAMTX}")
            return
        try:
            rtsp_port = int(self.local_port.get())
            onvif_port = int(self.onvif_port.get())
        except ValueError:
            self.log("ОШИБКА: порты должны быть числами.")
            if not self.autostart_mode:
                messagebox.showerror("Ошибка", "Порты должны быть числами.")
            return

        required = [(rtsp_port, "RTSP")]
        if self.onvif_enabled.get():
            required.append((onvif_port, "ONVIF"))
        for port, title in required:
            if is_port_in_use(port):
                msg = f"Порт {port} ({title}) уже используется."
                self.log("ОШИБКА: " + msg)
                if not self.autostart_mode:
                    messagebox.showerror("Порт занят", msg + " Измените порт или остановите другую службу.")
                return

        self.btn_start.configure(state=tk.DISABLED)
        self.btn_stop.configure(state=tk.NORMAL)
        self.lbl_status.configure(text="Статус: Запуск...", foreground="orange")
        self.var_bitrate.set("0 kbits/s")
        self.var_size.set("0 MB")
        self.var_uptime.set("00:00:00")
        self.last_bytes_received = 0
        self.last_update_time = time.time()
        self.start_stream_time = time.time()
        self.elapsed_seconds = 0

        self.active_bitrate = self.bitrate.get()
        self.active_fps = self.fps.get()
        self.active_capture_res = self.capture_res.get()
        self.active_target_width = self.target_width.get()

        threading.Thread(target=self._start_services_worker, daemon=True).start()

    def _start_services_worker(self):
        try:
            write_mediamtx_config(self.local_port.get())
            self.mediamtx_process = subprocess.Popen(
                [str(MEDIAMTX), str(MEDIAMTX_CONFIG)],
                cwd=str(APP_DIR), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            time.sleep(1.5)
            if self.mediamtx_process.poll() is not None:
                raise RuntimeError("MediaMTX завершился при запуске. Проверьте версию и файл mediamtx.yml.")

            if self.onvif_enabled.get():
                tw, th = self._stream_dimensions()
                try:
                    br = int(self.bitrate.get())
                except Exception:
                    br = 500
                try:
                    fps = int(self.fps.get())
                except Exception:
                    fps = 15
                self.onvif_server = ONVIFServer(
                    host="0.0.0.0",
                    port=int(self.onvif_port.get()),
                    advertised_ip=self.local_ip.get(),
                    rtsp_port=int(self.local_port.get()),
                    stream_path=self.stream_path.get().strip("/"),
                    camera_name=self.camera_name.get(),
                    username=self.onvif_user.get(),
                    password=self.onvif_password.get(),
                    bitrate=br,
                    fps=fps,
                    width=tw,
                    height=th,
                    debug_logging=self.onvif_debug.get()
                )
                self.onvif_server.start()
                self.root.after(0, self.var_onvif_status.set, "Работает; WS-Discovery включён")
                self.log(
                    f"ONVIF запущен: http://{self.local_ip.get()}:{self.onvif_port.get()}/onvif/device_service "
                    f"(bitrate={br} kbps, fps={fps}, {tw}x{th})"
                )

            self._start_ffmpeg_process()
            self._start_watchdog()
        except Exception as e:
            self.log(f"Ошибка запуска служб: {e}")
            self.root.after(0, self.stop_stream)

    def _start_watchdog(self):
        if self.watchdog_thread and self.watchdog_thread.is_alive():
            return
        self.watchdog_thread = threading.Thread(target=self._watchdog_worker, daemon=True)
        self.watchdog_thread.start()
        self.log("Сторожевой поток запущен (MediaMTX + FFmpeg).")

    def _watchdog_worker(self):
        api_url = "http://127.0.0.1:9997/v3/config/global/get"
        api_fail_count = 0

        while self.is_running and not self.closing:
            time.sleep(WATCHDOG_INTERVAL)
            if not self.is_running or self.closing:
                break

            mt = self.mediamtx_process
            if mt is None or mt.poll() is not None:
                if not self._restarting_mediamtx:
                    code = mt.returncode if mt is not None else "None"
                    self.log(f"MediaMTX завершился (код {code}). Перезапуск…")
                    self._restart_mediamtx_and_ffmpeg()
                continue

            api_ok = False
            try:
                with urllib.request.urlopen(api_url, timeout=1.5) as r:
                    if r.status == 200:
                        api_ok = True
            except Exception:
                api_ok = False

            if not api_ok:
                api_fail_count += 1
                if api_fail_count >= 3 and not self._restarting_mediamtx:
                    self.log("API MediaMTX не отвечает 3 цикла подряд. Перезапуск MediaMTX…")
                    self._restart_mediamtx_and_ffmpeg()
                continue
            else:
                api_fail_count = 0

            if self._restarting_ffmpeg or self._restarting_mediamtx:
                continue
            proc = self.ffmpeg_process
            if proc is not None and proc.poll() is not None:
                self._restarting_ffmpeg = True
                try:
                    self.log(f"FFmpeg завершился (код {proc.returncode}). "
                             f"Перезапуск через {FFMPEG_RESTART_DELAY} с…")
                    time.sleep(FFMPEG_RESTART_DELAY)
                    if self.is_running and not self.closing:
                        self._stop_ffmpeg(quiet=True)
                        self._start_ffmpeg_process()
                        self.log("FFmpeg перезапущен сторожевым потоком.")
                except Exception as e:
                    self.log(f"Ошибка перезапуска FFmpeg: {e}")
                finally:
                    self._restarting_ffmpeg = False

    def _restart_mediamtx_and_ffmpeg(self):
        if self._restarting_mediamtx:
            return
        self._restarting_mediamtx = True
        try:
            self._restarting_ffmpeg = True
            self._stop_ffmpeg(quiet=True)

            if self.mediamtx_process:
                try:
                    self.mediamtx_process.terminate()
                    self.mediamtx_process.wait(timeout=3)
                except Exception:
                    try:
                        self.mediamtx_process.kill()
                    except Exception:
                        pass
                self.mediamtx_process = None

            if not self.is_running or self.closing:
                return

            time.sleep(MEDIAMTX_RESTART_DELAY)
            if not self.is_running or self.closing:
                return

            write_mediamtx_config(self.local_port.get())
            self.mediamtx_process = subprocess.Popen(
                [str(MEDIAMTX), str(MEDIAMTX_CONFIG)],
                cwd=str(APP_DIR), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)
            )
            time.sleep(1.5)
            if self.mediamtx_process.poll() is not None:
                self.log("ОШИБКА: MediaMTX не запустился после перезапуска.")
                return

            self.log("MediaMTX перезапущен.")

            if not self.is_running or self.closing:
                return

            try:
                self._start_ffmpeg_process()
                self.log("FFmpeg перезапущен после перезапуска MediaMTX.")
            except Exception as e:
                self.log(f"Ошибка перезапуска FFmpeg после MediaMTX: {e}")
        except Exception as e:
            self.log(f"Ошибка перезапуска MediaMTX: {e}")
        finally:
            self._restarting_ffmpeg = False
            self._restarting_mediamtx = False

    def _build_ffmpeg_cmd(self, source, encoder):
        rtsp_target = f"rtsp://127.0.0.1:{self.local_port.get()}/{self.stream_path.get().strip('/')}"
        try:
            bitrate_int = int(self.bitrate.get() or 500)
        except Exception:
            bitrate_int = 500
        try:
            fps_int = int(self.fps.get() or 15)
        except Exception:
            fps_int = 15
        if fps_int <= 0:
            fps_int = 15
        if bitrate_int <= 0:
            bitrate_int = 500

        capture_res = self.capture_res.get()
        target_w = self.target_width.get()
        gop = max(1, fps_int)

        if encoder == "h264_qsv":
            pix_fmt = "nv12"
        else:
            pix_fmt = "yuv420p"

        dt = self._build_drawtext_filter() if self.show_timestamp.get() else None

        cmd = [str(FFMPEG), "-y"]

        if source == "ddagrab":
            is_hw_enc = encoder in ("h264_nvenc", "h264_qsv", "h264_amf")
            fc_parts = [f"ddagrab=output_idx=0:framerate={fps_int}"]
            if is_hw_enc:
                fc_parts.append("hwmap=derive_device=d3d11,format=bgra")
            else:
                fc_parts.append("hwdownload")
                fc_parts.append("format=bgra")

            fc_parts.append(f"scale={target_w}:-2")
            if dt:
                fc_parts.append(dt)

            fc = ",".join(fc_parts)
            cmd += ["-filter_complex", fc + "[out]", "-map", "[out]"]
        else:
            vf_parts = [f"scale={target_w}:-2"]
            if dt:
                vf_parts.append(dt)
            vf = ",".join(vf_parts)
            cmd += [
                "-f", "gdigrab", "-framerate", str(fps_int),
                "-video_size", capture_res, "-i", "desktop",
                "-vf", vf,
            ]

        if encoder == "h264_nvenc":
            cmd += [
                "-c:v", "h264_nvenc",
                "-preset", "p1",
                "-tune", "ll",
                "-rc", "cbr",
                "-b:v", f"{bitrate_int}k",
                "-maxrate", f"{bitrate_int}k",
                "-bufsize", f"{bitrate_int}k",
                "-g", str(gop),
                "-pix_fmt", pix_fmt,
            ]
        elif encoder == "h264_qsv":
            cmd += [
                "-c:v", "h264_qsv",
                "-preset", "veryfast",
                "-b:v", f"{bitrate_int}k",
                "-maxrate", f"{bitrate_int}k",
                "-bufsize", f"{bitrate_int}k",
                "-g", str(gop),
                "-pix_fmt", pix_fmt,
            ]
        elif encoder == "h264_amf":
            cmd += [
                "-c:v", "h264_amf",
                "-quality", "speed",
                "-rc", "cbr",
                "-b:v", f"{bitrate_int}k",
                "-maxrate", f"{bitrate_int}k",
                "-bufsize", f"{bitrate_int}k",
                "-g", str(gop),
                "-pix_fmt", pix_fmt,
            ]
        else:
            cmd += [
                "-c:v", "libx264",
                "-preset", "veryfast",
                "-tune", "zerolatency",
                "-profile:v", "baseline",
                "-level", "3.1",
                "-pix_fmt", pix_fmt,
                "-b:v", f"{bitrate_int}k",
                "-minrate", f"{bitrate_int}k",
                "-maxrate", f"{bitrate_int}k",
                "-bufsize", f"{bitrate_int}k",
                "-g", str(gop),
                "-keyint_min", str(gop),
                "-sc_threshold", "0",
                "-x264-params", "nal-hrd=cbr:force-cfr=1",
            ]

        cmd += [
            "-f", "rtsp",
            "-rtsp_transport", "tcp",
            rtsp_target,
        ]
        return cmd

    def _start_ffmpeg_process(self):
        base_source, base_encoder = self._resolve_source_and_encoder()

        candidates = [(base_source, base_encoder)]
        if base_source == "ddagrab":
            candidates.append(("gdigrab", base_encoder))
        if base_encoder != "libx264":
            candidates.append((base_source, "libx264"))
            if base_source == "ddagrab":
                candidates.append(("gdigrab", "libx264"))

        seen = set()
        unique = []
        for c in candidates:
            if c not in seen:
                seen.add(c)
                unique.append(c)
        candidates = unique

        last_err = None
        for source, encoder in candidates:
            try:
                cmd = self._build_ffmpeg_cmd(source, encoder)
            except Exception as e:
                last_err = f"build_cmd failed: {e}"
                continue

            try:
                proc = subprocess.Popen(
                    cmd, cwd=str(APP_DIR), stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), text=True
                )
            except Exception as e:
                last_err = f"popen failed: {e}"
                continue

            time.sleep(2.5)
            if proc.poll() is None:
                self.ffmpeg_process = proc
                self.is_running = True
                self.log(f"FFmpeg запущен: source={source}, encoder={encoder}, "
                         f"bitrate={bitrate_from_self(self)}k, fps={self.fps.get()}, "
                         f"GOP={max(1, int(self.fps.get() or 15))}")
                self.root.after(0, self.lbl_status.configure,
                                {"text": "Статус: Работает", "foreground": "green"})
                self.active_bitrate, self.active_fps = self.bitrate.get(), self.fps.get()
                self.active_capture_res = self.capture_res.get()
                self.active_target_width = self.target_width.get()

                if not self.monitor_thread or not self.monitor_thread.is_alive():
                    self.monitor_thread = threading.Thread(target=self.monitor_traffic_api, daemon=True)
                    self.monitor_thread.start()
                if not self.timer_thread or not self.timer_thread.is_alive():
                    self.timer_thread = threading.Thread(target=self.update_timer, daemon=True)
                    self.timer_thread.start()
                return

            code = proc.returncode
            last_err = f"FFmpeg упал с кодом {code} (source={source}, encoder={encoder})"
            self.log(last_err)
            try:
                proc.kill()
            except Exception:
                pass

        self.log(f"Не удалось запустить FFmpeg ни с одной конфигурацией: {last_err}")
        self.root.after(0, self.stop_stream)

    def restart_all_services(self):
        self.stop_stream(keep_buttons=True)
        time.sleep(1)
        self.start_stream()

    def _stop_ffmpeg(self, quiet=False):
        if self.ffmpeg_process:
            try:
                if self.ffmpeg_process.stdin:
                    self.ffmpeg_process.stdin.write("q")
                    self.ffmpeg_process.stdin.flush()
                self.ffmpeg_process.wait(timeout=2)
            except Exception:
                try:
                    self.ffmpeg_process.kill()
                except Exception:
                    pass
            self.ffmpeg_process = None
            if not quiet:
                self.log("FFmpeg остановлен.")

    def update_timer(self):
        while self.is_running:
            elapsed = int(time.time() - self.start_stream_time)
            h, rem = divmod(elapsed, 3600)
            m, s = divmod(rem, 60)
            self.root.after(0, self.var_uptime.set, f"{h:02d}:{m:02d}:{s:02d}")
            time.sleep(1)

    def monitor_traffic_api(self):
        api_url = "http://127.0.0.1:9997/v3/paths/list"
        time.sleep(2)
        while self.is_running:
            try:
                with urllib.request.urlopen(api_url, timeout=2) as response:
                    data = json.loads(response.read().decode("utf-8"))
                for item in data.get("items", []):
                    if item.get("name", "").strip("/") == self.stream_path.get().strip("/"):
                        bytes_received = item.get("bytesReceived", 0)
                        now = time.time()
                        delta = now - self.last_update_time
                        kbps = ((bytes_received - self.last_bytes_received) * 8 / 1024 / delta) if delta > 0 else 0
                        self.last_bytes_received = bytes_received
                        self.last_update_time = now
                        size_mb = bytes_received / (1024 * 1024)
                        self.root.after(0, self.update_stats, f"{kbps:.0f} kbits/s", f"{size_mb:.2f} MB")
                        break
            except Exception:
                pass
            time.sleep(1)

    def update_stats(self, bitrate, size):
        self.var_bitrate.set(bitrate)
        self.var_size.set(size)

    def test_onvif(self):
        url = f"http://127.0.0.1:{self.onvif_port.get()}/onvif/device_service"
        try:
            req = urllib.request.Request(url, method="GET")
            with urllib.request.urlopen(req, timeout=2) as response:
                messagebox.showinfo("Проверка ONVIF", f"HTTP-служба отвечает: {response.status}")
        except Exception as e:
            if self.onvif_server:
                messagebox.showinfo("Проверка ONVIF", "Служба запущена. SOAP endpoint ожидает POST-запросы.\nПроверка GET может вернуть HTTP 405.\n\n" + str(e))
            else:
                messagebox.showwarning("Проверка ONVIF", "ONVIF сейчас не запущен. Сначала запустите трансляцию.\n\n" + str(e))

    def stop_stream(self, keep_buttons=False):
        self.is_running = False
        self._stop_ffmpeg()
        if self.onvif_server:
            try:
                self.onvif_server.stop()
            except Exception as e:
                self.log(f"Ошибка остановки ONVIF: {e}")
            self.onvif_server = None
        self.root.after(0, self.var_onvif_status.set, "Остановлено")
        if self.mediamtx_process:
            try:
                self.mediamtx_process.terminate()
                self.mediamtx_process.wait(timeout=2)
            except Exception:
                try:
                    self.mediamtx_process.kill()
                except Exception:
                    pass
            self.mediamtx_process = None
            self.log("MediaMTX остановлен.")
        self.root.after(0, self.lbl_status.configure, {"text": "Статус: Остановлено", "foreground": "red"})
        if not keep_buttons:
            self.root.after(0, self.btn_start.configure, {"state": tk.NORMAL})
            self.root.after(0, self.btn_stop.configure, {"state": tk.DISABLED})

    def refresh_local_ip(self):
        detected = get_local_ip()
        if not detected or detected == "127.0.0.1":
            self.log(f"Не удалось определить локальный IP, используется {self.local_ip.get()}")
            return
        old = self.local_ip.get()
        self.local_ip.set(detected)
        self.update_generated_links()
        if old != detected:
            self.log(f"IP-адрес обновлён: {old} → {detected}")
        else:
            self.log(f"IP-адрес подтверждён: {detected}")
        self.save_settings()

    def save_settings(self):
        data = {
            "local_ip": self.local_ip.get(), "local_port": self.local_port.get(),
            "stream_path": self.stream_path.get(), "bitrate": self.bitrate.get(),
            "fps": self.fps.get(), "capture_res": self.capture_res.get(),
            "target_width": self.target_width.get(),
            "show_timestamp": bool(self.show_timestamp.get()),
            "capture_source": self.capture_source.get(),
            "video_codec": self.video_codec.get(),
            "onvif_debug": bool(self.onvif_debug.get()),
            "onvif_enabled": self.onvif_enabled.get(),
            "onvif_port": self.onvif_port.get(), "camera_name": self.camera_name.get(),
            "onvif_user": self.onvif_user.get(), "onvif_password": self.onvif_password.get(),
            "autostart": bool(self.autostart_enabled.get()),
            "access_password_hash": self.access_password_hash.get(),
            "fw_rule_onvif_port": self.fw_rule_onvif_port.get(),
            "fw_rule_rtsp_port": self.fw_rule_rtsp_port.get(),
        }
        try:
            CONFIG_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            self.log(f"Не удалось сохранить config.json: {e}")

    def load_settings(self):
        if CONFIG_FILE.exists():
            try:
                data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                for key, var in [
                    ("local_port", self.local_port),
                    ("stream_path", self.stream_path),
                    ("bitrate", self.bitrate),
                    ("fps", self.fps),
                    ("capture_res", self.capture_res),
                    ("target_width", self.target_width),
                    ("show_timestamp", self.show_timestamp),
                    ("capture_source", self.capture_source),
                    ("video_codec", self.video_codec),
                    ("onvif_debug", self.onvif_debug),
                    ("onvif_enabled", self.onvif_enabled),
                    ("onvif_port", self.onvif_port),
                    ("camera_name", self.camera_name),
                    ("onvif_user", self.onvif_user),
                    ("onvif_password", self.onvif_password),
                    ("autostart", self.autostart_enabled),
                    ("access_password_hash", self.access_password_hash),
                    ("fw_rule_onvif_port", self.fw_rule_onvif_port),
                    ("fw_rule_rtsp_port", self.fw_rule_rtsp_port),
                ]:
                    if key in data:
                        var.set(data[key])
                self.update_generated_links()
            except Exception as e:
                self.log(f"Не удалось загрузить config.json: {e}")

        if WINREG_AVAILABLE:
            actual = get_autostart()
            self.autostart_enabled.set(actual)

    def on_close(self):
        if self._has_access_password() and not self._ui_unlocked:
            if not self._ask_password("Пароль для выхода"):
                return
            self._ui_unlocked = True
        self._quit_app()

    def _quit_app(self):
        if self.closing:
            return
        self.closing = True
        try:
            self._close_settings_window()
        except Exception:
            pass
        try:
            self.stop_stream()
        except Exception:
            pass
        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
            self.tray_icon = None
        try:
            self.root.after(300, self.root.destroy)
        except Exception:
            self.root.destroy()


def bitrate_from_self(app):
    try:
        return int(app.bitrate.get())
    except Exception:
        return 500


if __name__ == "__main__":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    autostart_mode = "--autostart" in sys.argv
    root = tk.Tk()
    app = ScreenToNVRApp(root, autostart_mode=autostart_mode)
    root.mainloop()
