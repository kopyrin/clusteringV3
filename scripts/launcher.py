"""
scripts/launcher_v2.py — точка входа проекта Semantic Facet Analyzer.
Полное управление сборкой семантического ядра: все параметры и этапы.
"""
import copy
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

from common import (
    ROOT,
    VENV_DIR, VENV_PYTHON, REQUIREMENTS,
    CONFIG_DIR, CORE_CONFIG_FILE,
    DB_FILE, START_WORDS_FILE, DICT_DIR, SEED_DIR,
    CORE_OUTPUT_CSV, CORE_OUTPUT_TXT, CORE_CHECKPOINT,
    clear_screen, pause, error, success, screen, confirm, fmt_val,
    UNCHANGED,
    prompt_int, prompt_bool, prompt_choice,
    Field,
    load_yaml, save_yaml, _deep_merge,
)

# ============================================================
# VENV И ЗАПУСК СКРИПТОВ
# ============================================================

def run_script(module_name: str, args: list = None) -> bool:
    script = ROOT / "scripts" / module_name
    if not script.exists():
        error(f"скрипт не найден: scripts/{module_name}")
        return False
    cmd = [str(VENV_PYTHON), str(script)]
    if args:
        cmd.extend(args)
    return subprocess.call(cmd, cwd=str(ROOT)) == 0

def venv_exists() -> bool:
    return VENV_PYTHON.exists()

def create_venv():
    print("\n  Создание виртуального окружения...")
    rc = subprocess.call([sys.executable, "-m", "venv", str(VENV_DIR)], cwd=str(ROOT))
    if rc != 0:
        error("не удалось создать виртуальное окружение.")
        sys.exit(1)
    print("  Виртуальное окружение создано.")

def install_requirements():
    print("\n  Установка зависимостей...")
    if not REQUIREMENTS.exists():
        print(f"  Файл {REQUIREMENTS.name} не найден — пропускаем.")
        return
    rc = subprocess.call(
        [str(VENV_PYTHON), "-m", "pip", "install", "-r", str(REQUIREMENTS)],
        cwd=str(ROOT),
    )
    if rc != 0:
        error("установки зависимостей.")
        sys.exit(1)
    print("  Зависимости установлены.")

def ensure_venv():
    if not venv_exists():
        create_venv()
        install_requirements()

# ============================================================
# ПРОВЕРКИ ГОТОВНОСТИ
# ============================================================

def check_status() -> dict:
    kw = ROOT / "data" / "input" / "keywords.txt"
    env = ROOT / ".env"
    has_seed_csv = any(SEED_DIR.glob("*.csv")) if SEED_DIR.exists() else False
    has_seed_parts = any(SEED_DIR.glob("*.part*")) if SEED_DIR.exists() else False
    has_seed_gz = any(SEED_DIR.glob("*.csv.gz")) if SEED_DIR.exists() else False
    db_has_data = False
    if DB_FILE.exists():
        try:
            conn = sqlite3.connect(str(DB_FILE))
            count = conn.execute("SELECT COUNT(*) FROM words").fetchone()[0]
            conn.close()
            db_has_data = count > 0
        except Exception:
            pass
    kw_size_gb = kw_size_mb = 0
    if kw.exists():
        size_bytes = kw.stat().st_size
        kw_size_gb = size_bytes / (1024 ** 3)
        kw_size_mb = size_bytes / (1024 ** 2)
    return {
        "db": DB_FILE.exists(),
        "db_has_data": db_has_data,
        "db_size_mb": round(DB_FILE.stat().st_size / 1024 / 1024, 1) if DB_FILE.exists() else 0,
        "keywords": kw.exists(),
        "keywords_size_gb": kw_size_gb,
        "keywords_size_mb": kw_size_mb,
        "keywords_is_huge": kw_size_gb > 10,
        "env": env.exists(),
        "seed_csv": has_seed_csv,
        "seed_parts": has_seed_parts,
        "seed_gz": has_seed_gz,
        "need_init": not DB_FILE.exists() or not db_has_data,
    }

def print_status(status: dict):
    print("\n  Статус проекта:\n")
    if not status["db"]:
        print("    [!!] База данных: отсутствует")
        print("         -> выполните пункт 'Инициализация проекта'")
    if not status["keywords"]:
        print("    [--] keywords.txt: не найден")
        print(f"         -> положите файл в: {ROOT / 'data' / 'input' / 'keywords.txt'}")
    else:
        size_str = (f"{status['keywords_size_gb']:.2f} ГБ"
                    if status["keywords_size_gb"] >= 1
                    else f"{status['keywords_size_mb']:.1f} МБ")
        if status["keywords_is_huge"]:
            print(f"    [!] keywords.txt: {size_str} — ОГРОМНЫЙ, рекомендуется сжать")
        else:
            print(f"    [ok] keywords.txt: {size_str}")
    if not status["env"]:
        print("    [--] .env: не настроен")
        print(f"         -> создайте файл: {ROOT / '.env'}")
        print("         -> скопируйте из .env.example и укажите API-ключи")
    if status["db"] and status["keywords"] and status["env"]:
        print("    [ok] Всё готово к работе")
    print()

# ============================================================
# СПРАВКА ПЕРЕД ЗАПУСКОМ
# ============================================================

def show_help(title: str, desc: str, reads: list, writes: list, time_est: str):
    with screen(title):
        print(f"Что делает:\n  {desc}\n")
        print("Откуда читает:")
        for r in reads:
            print(f"  - {r}")
        print("Куда пишет:")
        for w in writes:
            print(f"  - {w}")
        print(f"\nВремя выполнения: {time_est}")
        input("Нажмите Enter для запуска...  ")

# ============================================================
# YAML КОНФИГ
# ============================================================

DEFAULT_CORE_BUILDER = {
    "max_core_size": 200,
    "min_connections": 1,
    "max_connections": None,
    "min_link_weight": 0,
    "min_word_freq": 0,
    "max_word_freq": None,
    "collect_all": True,
    "checkpoint": {"enabled": False, "interval": 10},
    "output": {"format": "csv", "include_all": True, "show_marks": True},
    "mark_dicts": {"enabled": True, "use_all": True, "files": []},
    "mark_groups": {"enabled": True, "groups": {}},
}

def load_core_config() -> dict:
    cfg = load_yaml(CORE_CONFIG_FILE)
    if not isinstance(cfg.get("core_builder"), dict):
        cfg["core_builder"] = {}
    cfg["core_builder"] = _deep_merge(DEFAULT_CORE_BUILDER, cfg["core_builder"])
    return cfg

def save_core_config(cfg: dict) -> bool:
    return save_yaml(CORE_CONFIG_FILE, cfg, backup=True)

# ============================================================
# ПОЛЯ ПАРАМЕТРОВ
# ============================================================

MAIN_FIELDS = [
    Field("max_core_size", "max_core_size", "int", "Макс. количество слов в ядре", min=1),
    Field("min_connections", "min_connections", "int", "Мин. связей кандидата", min=1),
    Field("max_connections", "max_connections", "int", "Макс. связей ('-' = не задан)", min=1, none=True),
    Field("min_link_weight", "min_link_weight", "int", "Мин. вес связи", min=0),
    Field("collect_all", "collect_all", "bool", "Собирать всех кандидатов"),
]

FREQ_FIELDS = [
    Field("min_word_freq", "min_word_freq", "int", "Мин. частота слова", min=0),
    Field("max_word_freq", "max_word_freq", "int", "Макс. частота слова ('-' = не задан)", min=0, none=True),
]

CHECKPOINT_FIELDS = [
    Field("enabled", "checkpoint.enabled", "bool", "Сохранять чекпоинты"),
    Field("interval", "checkpoint.interval", "int", "Сохранять каждые N итераций", min=1),
]

OUTPUT_FIELDS = [
    Field("format", "output.format", "choice", "Формат: csv, txt, both", options=["csv", "txt", "both"]),
    Field("include_all", "output.include_all", "bool", "Включать отсеянных в CSV"),
    Field("show_marks", "output.show_marks", "bool", "Показывать колонку 'метки'"),
]

# ============================================================
# УНИВЕРСАЛЬНЫЕ ЭКРАНЫ (ОСТАВЛЕНЫ КАК ЕСТЬ)
# ============================================================

def params_screen(title: str, cfg: dict, section: dict, fields: list):
    while True:
        with screen(title):
            print()
            for i, f in enumerate(fields, 1):
                print(f"  {i}. {f.label} = {fmt_val(section.get(f.key))}")
                print(f"     {f.help}")
            print()
            print("  0.  <- Назад (изменения сохраняются сразу)")
            choice = input("\n  Номер параметра для изменения: ").strip()
            if choice == "0":
                return
            if not choice.isdigit() or not (1 <= int(choice) <= len(fields)):
                continue
            f = fields[int(choice) - 1]
            cur = section.get(f.key)
            if f.type == "int":
                new = prompt_int(f.label, cur, allow_none=f.none, min_value=f.min)
            elif f.type == "bool":
                new = prompt_bool(f.label, cur)
            elif f.type == "choice":
                new = prompt_choice(f.label, cur, f.options)
            else:
                continue
            if new is UNCHANGED:
                continue
            section[f.key] = new
            if save_core_config(cfg):
                success(f"{f.label} = {fmt_val(new)}")

def toggle_list_screen(title: str, items: list, selected: set, header_note: str = "") -> tuple:
    while True:
        with screen(title):
            if header_note:
                print(f"\n  {header_note}\n")
            for i, name in enumerate(items, 1):
                mark = "x" if name in selected else "  "
                print(f"  {i:>3}. [{mark}] {name}")
            print()
            print("  Номер — вкл/выкл | 'все' — выбрать все | 'сброс' — снять все")
            print("  'e' — переключить общий флаг enabled (если применимо)")
            print("  0.  <- Назад")
            raw = input("\n  Ваш выбор: ").strip().lower()
            if raw == "0":
                return selected, False, None
            if raw == "e":
                return selected, False, True
            if raw == "все":
                return set(items), True, None
            if raw == "сброс":
                return set(), True, None
            if raw.isdigit() and 1 <= int(raw) <= len(items):
                name = items[int(raw) - 1]
                new_selected = set(selected)
                if name in new_selected:
                    new_selected.discard(name)
                else:
                    new_selected.add(name)
                return new_selected, True, None

# ============================================================
# МЕТКИ СЛОВАРЕЙ И ГРУПП (ОСТАВЛЕНЫ КАК ЕСТЬ)
# ============================================================

def core_mark_dicts_screen(cfg: dict):
    md = cfg["core_builder"]["mark_dicts"]
    while True:
        with screen("МЕТКИ СЛОВАРЕЙ (mark_dicts)"):
            files = sorted(p.name for p in DICT_DIR.glob("*.txt")) if DICT_DIR.exists() else []
            print(f"\n  Каталог: {DICT_DIR}  (файлов .txt: {len(files)})")
            print(f"  1. enabled = {fmt_val(md.get('enabled'))}")
            print(f"  2. use_all = {fmt_val(md.get('use_all'))}")
            print(f"  3. files   = {md.get('files') or '[]'}")
            print("  0.  <- Назад")
            choice = input("\n  Ваш выбор: ").strip()
            if choice == "0": return
            if choice == "1":
                new = prompt_bool("enabled", md.get("enabled"))
                if new is not UNCHANGED:
                    md["enabled"] = new
                    save_core_config(cfg)
            elif choice == "2":
                new = prompt_bool("use_all", md.get("use_all"))
                if new is not UNCHANGED:
                    md["use_all"] = new
                    save_core_config(cfg)
            elif choice == "3":
                core_dict_files_screen(cfg)

def core_dict_files_screen(cfg: dict):
    md = cfg["core_builder"]["mark_dicts"]
    if not DICT_DIR.exists(): return
    files = sorted(p.name for p in DICT_DIR.glob("*.txt"))
    if not files: return
    selected = set(md.get("files") or [])
    while True:
        new_selected, changed, _ = toggle_list_screen("ВЫБОР ФАЙЛОВ", files, selected)
        if not changed: return
        selected = new_selected
        md["files"] = sorted(selected)
        save_core_config(cfg)

def core_mark_groups_screen(cfg: dict):
    mg = cfg["core_builder"]["mark_groups"]
    with screen("МЕТКИ ГРУПП"):
        print("  (Управление группами вынесено в YAML, здесь только вкл/выкл)")
        print(f"  enabled = {fmt_val(mg.get('enabled'))}")
        new = prompt_bool("enabled", mg.get("enabled"))
        if new is not UNCHANGED:
            mg["enabled"] = new
            save_core_config(cfg)

# ============================================================
# СТАРТОВЫЕ СЛОВА (ОСТАВЛЕНЫ КАК ЕСТЬ)
# ============================================================

def _read_start_words() -> list:
    if not START_WORDS_FILE.exists(): return []
    with open(START_WORDS_FILE, "r", encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]

def _write_start_words(words: list):
    START_WORDS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(START_WORDS_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(words) + ("\n" if words else ""))

def core_start_words_screen():
    while True:
        words = _read_start_words()
        with screen("СТАРТОВЫЕ СЛОВА"):
            print(f"\n  Всего слов: {len(words)}")
            for i, w in enumerate(words[:30], 1):
                print(f"  {i:>3}. {w}")
            print("\n  1. Добавить слова\n  2. Удалить по номерам\n  3. Показать все\n  4. Очистить\n  0. Назад")
            choice = input("\n  Ваш выбор: ").strip()
            if choice == "0": return
            if choice == "1":
                raw = input("  Слова через запятую: ").strip()
                new_words = [w.strip().lower() for w in raw.split(",") if w.strip()]
                added = [w for w in new_words if w and w not in words]
                if added:
                    words.extend(added)
                    _write_start_words(words)
            elif choice == "2":
                raw = input("  Номера для удаления: ").strip()
                nums = sorted({int(x) for x in raw.split(",") if x.strip().isdigit()}, reverse=True)
                for n in nums:
                    if 1 <= n <= len(words): words.pop(n - 1)
                _write_start_words(words)
            elif choice == "3":
                print("\n".join(words)); pause()
            elif choice == "4":
                if confirm("Очистить?"): _write_start_words([]); pause()

# ============================================================
# ПРЕСЕТЫ И СПРАВКА (ОСТАВЛЕНЫ)
# ============================================================

CORE_PRESETS = {
    "1": {"name": "Быстрый", "values": {"max_core_size": 50, "min_connections": 2}},
    "2": {"name": "Стандартный", "values": {"max_core_size": 200, "min_connections": 1}},
    "3": {"name": "Глубокий", "values": {"max_core_size": 500, "min_connections": 1}},
}

def core_presets_screen(cfg: dict):
    with screen("ПРЕСЕТЫ"):
        for k, p in CORE_PRESETS.items(): print(f"  {k}. {p['name']}")
        print("  0. Назад")
        choice = input("\n  Выбор: ").strip()
        if choice in CORE_PRESETS:
            if confirm(f"Применить {CORE_PRESETS[choice]['name']}?"):
                cfg["core_builder"] = _deep_merge(cfg["core_builder"], CORE_PRESETS[choice]["values"])
                save_core_config(cfg)

def core_help_screen():
    with screen("СПРАВКА"):
        print("  Все тонкие настройки теперь в config/graph_builder.yaml")
        pause()

# ============================================================
# ЗАПУСКИ
# ============================================================

def core_launch(cfg: dict, extra_args: list = None, mode: str = "Запуск"):
    with screen(f"СБОРКА ЯДРА — {mode}"):
        print(f"\n  Стартовых слов: {len(_read_start_words())}")
        print("\n  Запускаю core_builder.py...")
    choice = input("  Enter — запуск, 0 — отмена: ").strip()
    if choice == "0": return
    run_script("core_builder.py", extra_args)
    pause()

def core_check_indexes():
    run_script("core_builder.py", ["--check.py-indexes"])
    pause()

# ============================================================
# ГЛАВНОЕ МЕНЮ (СОХРАНЕНО)
# ============================================================

def menu_core(status: dict):
    while True:
        try:
            cfg = load_core_config()
        except Exception as e:
            error(f"Ошибка конфига: {e}"); pause(); return
        cb = cfg["core_builder"]
        with screen("СБОРКА СЕМАНТИЧЕСКОГО ЯДРА"):
            print(f"\n  Конфиг: config/core_builder.yaml")
            print(f"  Сейчас: max_core_size={cb.get('max_core_size')}   min_conn={cb.get('min_connections')}")
            print(f"  Стартовых слов: {len(_read_start_words())}")
            print("\n  -- ЗАПУСК --")
            print("   1. Запуск сборки")
            print("   2. Запуск с таймингом")
            print("   3. Запуск с профилированием")
            print("   4. Проверить индексы БД")
            print("  -- ПАРАМЕТРЫ --")
            print("   5. Основные параметры (max_core_size)")
            print("   6. Фильтры частотности")
            print("   7. Чекпоинты")
            print("   8. Параметры вывода")
            print("   9. Метки словарей")
            print("  10. Метки групп")
            print("  11. Стартовые слова")
            print("  -- СЕРВИС --")
            print("  12. Пресеты")
            print("  13. Показать конфиг")
            print("  14. Сброс")
            print("  15. Справка")
            print("\n   0. <- Назад")
        choice = input("\n  Ваш выбор: ").strip()
        handlers = {
            "1":  lambda: core_launch(cfg),
            "2":  lambda: core_launch(cfg, ["--timing"]),
            "3":  lambda: core_launch(cfg, ["--profile"]),
            "4":  core_check_indexes,
            "5":  lambda: params_screen("ОСНОВНЫЕ", cfg, cb, MAIN_FIELDS),
            "6":  lambda: params_screen("ЧАСТОТЫ", cfg, cb, FREQ_FIELDS),
            "7":  lambda: params_screen("ЧЕКПОИНТЫ", cfg, cb["checkpoint"], CHECKPOINT_FIELDS),
            "8":  lambda: params_screen("ВЫВОД", cfg, cb["output"], OUTPUT_FIELDS),
            "9":  lambda: core_mark_dicts_screen(cfg),
            "10": lambda: core_mark_groups_screen(cfg),
            "11": core_start_words_screen,
            "12": lambda: core_presets_screen(cfg),
            "13": lambda: core_show_config_screen(cfg),
            "14": lambda: core_reset_screen(cfg),
            "15": core_help_screen,
        }
        if choice == "0": return
        if choice in handlers: handlers[choice]()
        else: error("Неверный выбор"); pause()

def menu_init(status: dict):
    run_script("data_tools.py", ["init"]); pause()

def menu_build_graph(status: dict):
    run_script("graph_builder.py"); pause()

def menu_filter_keywords(status: dict):
    run_script("data_tools.py", ["filter"]); pause()

def menu_hypotheses(status: dict):
    run_script("hypothesis_finder.py"); pause()

def menu_facets(status: dict):
    run_script("facet_processor.py"); pause()

def menu_help(status: dict):
    with screen("СПРАВКА"):
        print("  Semantic Facet Analyzer")
        pause()

def menu_export_db(status: dict):
    run_script("data_tools.py", ["export"]); pause()

MENU_ITEMS = [
    ("init", lambda s: "Инициализация", lambda s: s["need_init"], menu_init),
    ("export_db", lambda s: "Экспорт БД", lambda s: s["db"] and s["db_has_data"], menu_export_db),
    ("filter", lambda s: "Сжать keywords.txt", lambda s: s["keywords"], menu_filter_keywords),
    ("build", lambda s: "Сборка графа (graph_builder.py)", lambda s: s["keywords"], menu_build_graph),
    ("core", lambda s: "Сборка ядра (core_builder.py)", lambda s: s["db"], menu_core),
    ("hypotheses", lambda s: "Гипотезы", lambda s: s["db"], menu_hypotheses),
    ("facets", lambda s: "Классификация (ИИ)", lambda s: s["env"], menu_facets),
    ("help", lambda s: "Справка", lambda s: True, menu_help),
]

def render_and_dispatch(status: dict) -> bool:
    print("\n  МЕНЮ ЗАПУСКА\n")
    visible = [(i + 1, key, label_fn(status), handler)
               for i, (key, label_fn, visible_fn, handler) in enumerate(MENU_ITEMS)
               if visible_fn(status)]
    for num, key, label, _ in visible:
        print(f"  {num}. {label}")
    print("  0. Выход\n")
    choice = input("  Выберите действие: ").strip()
    if choice == "0": return False
    if choice.isdigit():
        idx = int(choice)
        match = [item for item in visible if item[0] == idx]
        if match:
            _, _, _, handler = match[0]
            handler(status)
            clear_screen()
            return True
    error("Неверный выбор."); pause()
    return True

def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ensure_venv()
    while True:
        status = check_status()
        clear_screen()
        print("\n  Semantic Facet Analyzer — Лаунчер\n")
        print_status(status)
        if not render_and_dispatch(status):
            clear_screen()
            print("\n  До свидания!\n")
            break

if __name__ == "__main__":
    main()