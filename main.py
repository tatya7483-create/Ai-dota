# -*- coding: utf-8 -*-
"""
Ai-dota — легковесная утилита в системном трее для Windows 10.

Скриншот экрана ПК -> push на телефон через ADB -> авто-прикрепление
к чату имитацией нажатий пальцем, а также отправка текста из ПК в чат
через ADBKeyboard.

Ресурсы: в простое ~0% CPU, память в районе 40 МБ (pystray + tkinter).
Все команды ADB и паузы выполняются в фоновых потоках.
"""

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk

import keyboard
import mss
from mss.tools import to_png
import pystray
from PIL import Image, ImageDraw

APP_NAME = "Ai-dota"

REMOTE_DIR = "/sdcard/Pictures/PC_Screenshots"
REMOTE_FILE = REMOTE_DIR + "/latest.png"

# CREATE_NO_WINDOW — не мелькать консольным окном при каждом adb (для .exe)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

DEFAULT_CONFIG = {
    "phone_ip": "192.168.1.100",
    "phone_port": "40859",
    "hotkey_screenshot": "ctrl+shift+a",
    "hotkey_text": "ctrl+shift+d",
    "coords_plus_button": [1000, 1500],
    "coords_first_image": [200, 1400],
    "coords_send_button": [1000, 1500],
    # Поле ввода чата: отдельные координаты для сценария «после фото» и «при тексте»
    "coords_input_after_photo": [450, 1600],
    "coords_input_before_text": [450, 1700],
}

COORDS_KEYS = (
    "coords_plus_button",
    "coords_first_image",
    "coords_send_button",
    "coords_input_after_photo",
    "coords_input_before_text",
)

# Единый «флаг» потока: один сценарий за раз, чтобы тапы не перемешивались
_flow_lock = threading.Lock()

# Окно tkinter живёт в ОДНОМ выделенном потоке: создавать/уничтожать Tk
# в разных потоках — частая причина редких самозакрытий процесса.
_ui_lock = threading.Lock()
_ui_queue = queue.Queue()
_ui_thread = None
_ui_pending = False

_mutex_handle = None  # хендл мьютекса держим в глобальной переменной (иначе GC его закроет)

ICON = None  # присваивается в main(), для уведомлений из потоков


class AdbError(Exception):
    """Проблема с ADB / подключением устройства."""


class ConfigError(Exception):
    """Проблема с config.json (не заданы координаты и т.п.)."""


# --------------------------------------------------------------------------- #
#  Конфигурация
# --------------------------------------------------------------------------- #

def app_dir():
    """Каталог рядом с exe (PyInstaller) или со скриптом."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


CONFIG_PATH = os.path.join(app_dir(), "config.json")
LOG_PATH = os.path.join(app_dir(), "ai_dota.log")

_log_lock = threading.Lock()


def log(message):
    """Крошечный лог рядом с exe — для диагностики самозакрытий."""
    try:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with _log_lock:
            try:
                if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 200000:
                    os.remove(LOG_PATH)
            except OSError:
                pass
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write("[%s] %s\n" % (stamp, message))
    except Exception:
        pass  # лог не должен ломать программу


def load_config():
    """Прочитать config.json; при первом запуске — создать с дефолтами."""
    if not os.path.exists(CONFIG_PATH):
        try:
            save_config(DEFAULT_CONFIG)
        except OSError as e:
            # каталог рядом с exe может быть защищён (Program Files и т.п.) —
            # не роняем программу, работаем с дефолтами в памяти
            log("не удалось создать config.json: %r" % e)
        return dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError("config.json — не объект")
        cfg = dict(DEFAULT_CONFIG)
        cfg.update(data)
        return cfg
    except (ValueError, OSError) as e:
        log("config.json повреждён: %r" % e)
        raise ConfigError("config.json повреждён: %s" % e)


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=4)


def check_coords(cfg):
    """Координаты обязаны быть [x, y], целые положительные числа."""
    missing = []
    for key in COORDS_KEYS:
        v = cfg.get(key)
        ok = (
            isinstance(v, (list, tuple))
            and len(v) == 2
            and all(isinstance(i, int) and not isinstance(i, bool) and i > 0 for i in v)
        )
        if not ok:
            missing.append(key)
    if missing:
        raise ConfigError(
            "Не заданы координаты: %s. Откройте «Настройки» и впишите свои значения."
            % ", ".join(missing)
        )


# --------------------------------------------------------------------------- #
#  ADB
# --------------------------------------------------------------------------- #

def _run(args, timeout=20):
    """Запуск внешней команды без консольного окна."""
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=_NO_WINDOW,
    )


def ensure_device(cfg):
    """adb connect (если задан IP) + проверка, что устройство видно."""
    ip = str(cfg.get("phone_ip", "") or "").strip()
    port = str(cfg.get("phone_port", "") or "").strip()
    if ip and port:
        try:
            _run(["adb", "connect", "%s:%s" % (ip, port)], timeout=4)
        except Exception:
            pass  # USB-подключение тоже подходит — не ругаемся
    try:
        out = _run(["adb", "devices"], timeout=8).stdout
    except FileNotFoundError:
        raise AdbError("adb не найден в PATH. Установите Android platform-tools.")
    except subprocess.TimeoutExpired:
        raise AdbError("Команда adb devices не отвечает.")
    devices = [
        line for line in out.splitlines()[1:]
        if "\tdevice" in line
    ]
    if not devices:
        raise AdbError(
            "Устройство не подключено (adb devices пуст). "
            "Проверьте кабель / adb connect %s:%s." % (ip or "IP", port or "PORT")
        )


def _tap(cfg, key):
    x, y = cfg[key]
    _run(["adb", "shell", "input", "tap", str(int(x)), str(int(y))])


def _quote_for_shell(text):
    """Экранирование текста для командной строки телефона."""
    text = text.replace("\r", " ").replace("\n", " ")
    text = text.replace("\\", "\\\\").replace('"', '\\"')
    text = text.replace("$", "\\$").replace("`", "\\`")
    return '"%s"' % text


# --------------------------------------------------------------------------- #
#  Уведомления
# --------------------------------------------------------------------------- #

def notify(title, message):
    if ICON is None:
        return
    try:
        ICON.notify(str(message), str(title))
    except Exception:
        pass


def _spawn(fn):
    def runner():
        try:
            fn()
        except Exception as e:  # последний рубеж — не роняем поток молча
            log("фоновая задача %s: %r" % (getattr(fn, "__name__", fn), e))
            notify("Ошибка", str(e))

    try:
        threading.Thread(target=runner, daemon=True).start()
    except Exception as e:
        log("не удалось запустить поток %s: %r" % (getattr(fn, "__name__", fn), e))
        notify("Ошибка", str(e))


# --------------------------------------------------------------------------- #
#  Функционал 1: скриншот + автоприкрепление
# --------------------------------------------------------------------------- #

def do_screenshot():
    if not _flow_lock.acquire(blocking=False):
        notify("Занято", "Предыдущая операция ещё выполняется.")
        return
    local = os.path.join(tempfile.gettempdir(), "ai_dota_shot.png")
    log("скриншот: старт")
    try:
        cfg = load_config()
        ensure_device(cfg)
        check_coords(cfg)

        # 1. Скриншот всего экрана ПК (mss — максимально легковесно)
        with mss.mss() as sct:
            shot = sct.grab(sct.monitors[0])  # монитор 0 = все мониторы
            to_png(shot.rgb, shot.size, output=local)
        log("скриншот: снимок снят")

        # 2. push на телефон
        _run(["adb", "shell", "mkdir", "-p", REMOTE_DIR])
        _run(["adb", "push", local, REMOTE_FILE])

        # 3. КРИТИЧЕСКИ ВАЖНО: уведомить медиасканер о новом файле
        _run([
            "adb", "shell", "am", "broadcast",
            "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
            "-d", "file://" + REMOTE_FILE,
        ])
        log("скриншот: push + медиасканер ок")

        # 4. Умное ожидание: Android индексирует файл (2.5 с из диапазона 2–3)
        time.sleep(2.5)

        # 5. Авто-прикрепление с паузами
        _tap(cfg, "coords_plus_button")   # открыть меню «+»
        time.sleep(1.0)                   # прогрузка панели
        _tap(cfg, "coords_first_image")   # выбор свежего скриншота
        time.sleep(1.5)                   # прикрепление к чату

        # Автонажатие на поле ввода (координаты «после фото» из config.json)
        _tap(cfg, "coords_input_after_photo")
        time.sleep(0.5)                   # поле фокусируется, клавиатура открывается
        log("скриншот: тапы ок")

        notify("Готово", "Скриншот отправлен в чат.")
    except (AdbError, ConfigError) as e:
        log("скриншот: %s" % e)
        notify("Ошибка", str(e))
    except subprocess.TimeoutExpired:
        log("скриншот: таймаут ADB")
        notify("Ошибка", "ADB: команда выполняется слишком долго.")
    except Exception as e:
        log("скриншот: %r" % e)
        notify("Ошибка", "Скриншот: %s" % e)
    finally:
        # 6. Удаляем локальный скриншот с ПК
        try:
            if os.path.exists(local):
                os.remove(local)
        except OSError:
            pass
        _flow_lock.release()


# --------------------------------------------------------------------------- #
#  Функционал 2: текст -> ADBKeyboard -> кнопка «Отправить»
# --------------------------------------------------------------------------- #

def send_text(cfg, text):
    log("текст: отправка начата")
    ensure_device(cfg)
    check_coords(cfg)
    # 1. Сначала нажать поле ввода (координаты «при тексте» из config.json)
    _tap(cfg, "coords_input_before_text")
    time.sleep(0.5)
    # 2. adb shell am broadcast -a ADB_INPUT_TEXT --es msg "<текст>"
    _run([
        "adb", "shell",
        "am broadcast -a ADB_INPUT_TEXT --es msg %s" % _quote_for_shell(text),
    ])
    time.sleep(0.5)
    # 3. Кнопка «Отправить»
    _tap(cfg, "coords_send_button")
    log("текст: тапы и broadcast ок")


def open_text_window():
    """Попросить UI-поток показать окно ввода текста.

    Tk создаётся/уничтожается ТОЛЬКО в одном потоке (_ui_worker) —
    частые создания Tk в разных потоках вызывали редкие краши процесса.
    """
    global _ui_thread, _ui_pending
    with _ui_lock:
        if _ui_pending:
            return  # окно уже открыто или стоит в очереди
        _ui_pending = True
        if _ui_thread is None or not _ui_thread.is_alive():
            _ui_thread = threading.Thread(
                target=_ui_worker, daemon=True, name="ai-dota-ui"
            )
            _ui_thread.start()
    log("текст: запрос окна ввода")
    _ui_queue.put("open")


def _ui_worker():
    """Единственный поток для tkinter: ждёт запросы и открывает окна."""
    global _ui_pending
    while True:
        _ui_queue.get()
        try:
            _run_text_window()
        except Exception as e:
            log("окно ввода: %r" % e)
            notify("Ошибка", "Окно ввода: %s" % e)
        finally:
            with _ui_lock:
                _ui_pending = False


def _run_text_window():
    """Небольшое topmost-окно tkinter по центру экрана (только в _ui_worker)."""
    root = tk.Tk()
    root.title(APP_NAME + " — текст")
    root.attributes("-topmost", True)          # поверх всех окон
    root.resizable(False, False)

    w, h = 420, 96
    x = (root.winfo_screenwidth() - w) // 2    # по центру
    y = (root.winfo_screenheight() - h) // 2
    root.geometry("%dx%d+%d+%d" % (w, h, x, y))

    label = tk.Label(root, text="Введите текст и нажмите Enter", anchor="w")
    label.pack(fill="x", padx=10, pady=(10, 2))
    entry = tk.Entry(root, font=("Segoe UI", 11))
    entry.pack(fill="x", padx=10, ipady=4)
    entry.focus_set()

    result = {"error": None}
    done = threading.Event()

    def submit(_event=None):
        text = entry.get().strip()
        if not text:
            root.destroy()
            return
        entry.configure(state="disabled")
        label.configure(text="Отправляю…")

        def worker():
            try:
                cfg = load_config()
                if not _flow_lock.acquire(blocking=True, timeout=60):
                    raise ConfigError("Другая операция уже выполняется.")
                try:
                    send_text(cfg, text)
                finally:
                    _flow_lock.release()
            except (AdbError, ConfigError) as e:
                result["error"] = str(e)
            except Exception as e:
                result["error"] = "Текст: %s" % e
            finally:
                if result["error"]:
                    log("текст: %s" % result["error"])
                done.set()

        threading.Thread(target=worker, daemon=True).start()
        # Ждём завершения ADB, не блокируя главный цикл окна
        def poll():
            if not done.is_set():
                root.after(100, poll)
                return
            if result["error"]:
                notify("Ошибка", result["error"])
            else:
                notify("Готово", "Текст отправлен в чат.")
            try:
                root.destroy()
            except Exception:
                pass
        root.after(100, poll)
        return "break"

    def on_escape(_event=None):
        root.destroy()

    entry.bind("<Return>", submit)
    root.bind("<Escape>", on_escape)
    root.protocol("WM_DELETE_WINDOW", on_escape)

    log("текст: окно открыто, ждёт ввода")
    root.mainloop()


# --------------------------------------------------------------------------- #
#  Трей
# --------------------------------------------------------------------------- #

def make_icon_image():
    """Простая иконка 64x64, генерируется кодом (без бинарных ассетов)."""
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([2, 2, 62, 62], radius=14, fill=(28, 96, 210, 255))
    d.ellipse([16, 16, 48, 48], outline=(255, 255, 255, 255), width=5)
    d.ellipse([27, 27, 37, 37], fill=(255, 255, 255, 255))
    d.rectangle([40, 10, 54, 20], fill=(255, 255, 255, 255))
    return img


def on_menu_screenshot(icon, item):
    _spawn(do_screenshot)


def on_menu_text(icon, item):
    _spawn(open_text_window)


def on_menu_settings(icon, item):
    def open_cfg():
        try:
            if not os.path.exists(CONFIG_PATH):
                save_config(DEFAULT_CONFIG)
            os.startfile(CONFIG_PATH)  # откроется ассоциированный редактор
        except Exception as e:
            try:
                subprocess.Popen(["notepad.exe", CONFIG_PATH], creationflags=_NO_WINDOW)
            except Exception:
                notify("Ошибка", "Не открыть настройки: %s" % e)

    _spawn(open_cfg)


def on_menu_exit(icon, item):
    log("нажат пункт меню «Выход»")
    try:
        keyboard.unhook_all_hotkeys()
    except Exception:
        pass
    icon.stop()


def build_menu():
    return pystray.Menu(
        pystray.MenuItem("Сделать скриншот и прикрепить", on_menu_screenshot, default=True),
        pystray.MenuItem("Ввести текст", on_menu_text),
        pystray.MenuItem("Настройки", on_menu_settings),
        pystray.Menu.SEPARATOR,               # защита от случайного клика по «Выход»
        pystray.MenuItem("Выход", on_menu_exit),
    )


# --------------------------------------------------------------------------- #
#  Горячие клавиши и запуск
# --------------------------------------------------------------------------- #

def register_hotkeys(cfg):
    shot_key = str(cfg.get("hotkey_screenshot") or DEFAULT_CONFIG["hotkey_screenshot"])
    text_key = str(cfg.get("hotkey_text") or DEFAULT_CONFIG["hotkey_text"])
    err = None
    try:
        keyboard.add_hotkey(shot_key, lambda: _spawn(do_screenshot), suppress=False)
        keyboard.add_hotkey(text_key, lambda: _spawn(open_text_window), suppress=False)
    except Exception as e:
        err = "Не удалось зарегистрировать хоткеи (%s / %s): %s" % (shot_key, text_key, e)
    if err:
        log(err)
        threading.Timer(1.0, lambda: notify("Ошибка", err)).start()


def ensure_single_instance():
    """Один экземпляр: второй запуск — сообщение и выход."""
    if sys.platform != "win32":
        return
    import ctypes

    global _mutex_handle
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    k32.CreateMutexW.restype = ctypes.c_void_p
    _mutex_handle = k32.CreateMutexW(None, False, "Global\\AiDotaTrayMutex")
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        u32 = ctypes.WinDLL("user32", use_last_error=True)
        u32.MessageBoxW.argtypes = [
            ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint
        ]
        u32.MessageBoxW.restype = ctypes.c_int
        u32.MessageBoxW(
            0, "Ai-dota уже запущен (значок в трее).", APP_NAME, 0x30
        )
        sys.exit(0)


def _install_excepthooks():
    """Любое необработанное исключение попадает в лог, а не исчезает молча."""
    prev_sys = sys.excepthook

    def sys_hook(tp, val, tb):
        log("FATAL %s: %r" % (getattr(tp, "__name__", tp), val))
        try:
            prev_sys(tp, val, tb)
        except Exception:
            pass

    def thread_hook(args):
        log("THREAD %s: %r" % (getattr(args.thread, "name", "?"), args.exc_value))

    sys.excepthook = sys_hook
    threading.excepthook = thread_hook


def main():
    global ICON
    _install_excepthooks()
    ensure_single_instance()
    log("запуск (frozen=%s)" % bool(getattr(sys, "frozen", False)))

    cfg_error = None
    try:
        cfg = load_config()
    except ConfigError as e:
        cfg_error = str(e)
        cfg = dict(DEFAULT_CONFIG)

    ICON = pystray.Icon(APP_NAME, make_icon_image(), APP_NAME, menu=build_menu())
    log("трей создан")
    register_hotkeys(cfg)
    log("хоткеи зарегистрированы")
    if cfg_error:
        threading.Timer(
            1.0, lambda: notify("Ошибка", "config.json: %s" % cfg_error)
        ).start()

    import atexit
    atexit.register(lambda: log("atexit: интерпретатор завершается"))

    log("цикл трея стартует")
    try:
        ICON.run()  # главный поток: цикл сообщений Windows (0% CPU в простое)
    except Exception as e:
        log("ЦИКЛ ТРЕЯ ЗАВЕРШИЛСЯ С ОШИБКОЙ: %r" % (e,))
        raise
    finally:
        log("цикл трея завершён, выход")
        try:
            keyboard.unhook_all_hotkeys()
        except Exception:
            pass


if __name__ == "__main__":
    main()
