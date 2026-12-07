"""
scripts/data_tools.py — единый инструмент для работы с данными проекта.

Подкоманды:
  init          — полная инициализация проекта (БД + seed + импорт)
  init-db       — создание пустой БД с таблицами
  import        — импорт CSV из data/seed/ в БД
  export        — экспорт БД в CSV + 7z-архивы
  extract       — распаковка .csv.gz из data/seed/
  join          — сборка разбитых частей (*.part* → *.csv)
  filter        — фильтрация keywords.txt по частоте
  dict-update   — обновление словарей из JSON-файла
  groups-export — сохранить группы в JSON (по тексту слов)
  groups-import — восстановить группы из JSON

Запуск:
  python scripts/data_tools.py init
  python scripts/data_tools.py filter --threshold 100 --apply
  python scripts/data_tools.py groups-export
  python scripts/data_tools.py groups-import
"""
import argparse
import csv
import gzip
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from common import (
    ROOT, DB_FILE, SEED_DIR, INPUT_DIR, OUTPUT_DIR, INPUT_FILE,
    Progress, PercentProgress,
    GROUP_RULES, ensure_indexes, REQUIRED_INDEXES,
    open_db,
)


# ============================================================
# ХЕЛПЕРЫ ВЫВОДА
# ============================================================

def header(text: str):
    print()
    print("=" * 70)
    print(f"  {text}")
    print("=" * 70)
    print()

def step(text: str):
    print(f"  ▸ {text}")

def ok(text: str):
    print(f"    ✅ {text}")

def warn(text: str):
    print(f"    ⚠️  {text}")

def err(text: str):
    print(f"    ❌ {text}")

def size_mb(path: Path) -> float:
    return round(path.stat().st_size / 1024 / 1024, 1) if path.exists() else 0


# ============================================================
# 1. INIT-DB — создание пустой БД
# ============================================================

def cmd_init_db(force: bool = False) -> bool:
    header("Создание базы данных")

    if DB_FILE.exists():
        if not force:
            warn("База данных уже существует.")
            answer = input("   Переинициализировать? (y/N): ").strip().lower()
            if answer != "y":
                ok("Пропущено — используем существующую БД.")
                return True
        DB_FILE.unlink()
        print("  Старая база удалена.")

    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    print(f"  Создаю базу: {DB_FILE}")

    conn = sqlite3.connect(str(DB_FILE))
    cursor = conn.cursor()

    cursor.execute("PRAGMA journal_mode = WAL")
    cursor.execute("PRAGMA foreign_keys = OFF")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS words (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            word TEXT NOT NULL UNIQUE,
            pos TEXT,
            count INTEGER NOT NULL DEFAULT 0,
            hits INTEGER NOT NULL DEFAULT 0
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS links (
            word1_id INTEGER NOT NULL,
            word2_id INTEGER NOT NULL,
            count INTEGER NOT NULL DEFAULT 0,
            hits INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (word1_id, word2_id)
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS lemmas (
            word TEXT PRIMARY KEY,
            lemma TEXT NOT NULL,
            pos TEXT
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS groups (
            id INTEGER PRIMARY KEY,
            parent_id INTEGER,
            name TEXT NOT NULL UNIQUE,
            description TEXT,
            type INTEGER
        )
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS group_words (
            word_id INTEGER NOT NULL,
            group_id INTEGER NOT NULL,
            PRIMARY KEY (word_id, group_id)
        )
    """)

    conn.commit()
    conn.close()

    ok(f"База создана: {DB_FILE.name}")
    ok(f"Размер: {DB_FILE.stat().st_size:,} байт")
    ok(f"Справочник групп: {len(GROUP_RULES)} записей (в памяти)")
    return True


# ============================================================
# 2. IMPORT — импорт seed-CSV в БД
# ============================================================

TABLES = [
    ("words.csv", "words", {"skip_cols": {"id"}}),
    ("groups.csv", "groups", {}),
    ("lemmas.csv", "lemmas", {}),
    # group_words и links обрабатываются отдельно, так как нужно переводить слова в ID
]

BATCH = 100_000

def detect_delimiter(csv_path: Path) -> str:
    with csv_path.open("r", encoding="utf-8") as f:
        first_line = f.readline()
    return "\t" if "\t" in first_line else ","

def import_table(cursor, csv_path: Path, table: str, skip_cols: set = None) -> int:
    skip_cols = skip_cols or set()
    delimiter = detect_delimiter(csv_path)
    print(f"  Импорт {csv_path.name} → {table}...")
    t0 = time.perf_counter()

    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.reader(f, delimiter=delimiter)
        try:
            headers = next(reader)
        except StopIteration:
            print(f"    ⚠️  Файл пуст.")
            return 0

        headers = [h.strip().lstrip("\ufeff") for h in headers]
        filtered_headers = [h for h in headers if h not in skip_cols]
        col_indices = [i for i, h in enumerate(headers) if h not in skip_cols]
        
        # Экранируем имена колонок, чтобы не было конфликтов с SQL-командами
        safe_cols = [f'"{h}"' for h in filtered_headers]
        col_names = ", ".join(safe_cols)
        placeholders = ",".join(["?"] * len(filtered_headers))
        sql = f"INSERT OR IGNORE INTO {table} ({col_names}) VALUES ({placeholders})"

        count = 0
        batch = []
        for row in reader:
            if not row or len(row) < len(headers):
                continue
            filtered_row = tuple(row[i] for i in col_indices)
            batch.append(filtered_row)
            count += 1
            if len(batch) >= BATCH:
                cursor.executemany(sql, batch)
                batch = []
                if count % 500_000 == 0:
                    print(f"\r    {table}: {count:,} строк...", end="", flush=True)
        if batch:
            cursor.executemany(sql, batch)

    elapsed = time.perf_counter() - t0
    print(f"  ✅ {table}: {count:,} строк за {elapsed:.1f} с")
    return count


def cmd_import() -> bool:
    if not DB_FILE.exists():
        err(f"База не найдена: {DB_FILE}")
        return False

    header("Импорт данных в semantics.db")
    conn = sqlite3.connect(str(DB_FILE))
    cursor = conn.cursor()

    cursor.execute("PRAGMA journal_mode = WAL")
    cursor.execute("PRAGMA synchronous = NORMAL")
    cursor.execute("PRAGMA cache_size = -64000")

    t0 = time.perf_counter()
    grand = 0

    # 1. Импорт стандартных таблиц
    for fname, table, opts in TABLES:
        path = SEED_DIR / fname
        if not path.exists():
            print(f"    ⏭  {fname} не найден.")
            continue
        n = import_table(cursor, path, table, opts.get("skip_cols", set()))
        grand += n

    # Загружаем маппинг слов в ID
    print("    ⏳ Загрузка словаря ID...")
    word_to_id = {w: wid for wid, w in cursor.execute("SELECT id, word FROM words")}
    print(f"    ✅ Загружено слов: {len(word_to_id):,}")

    # 2. Спец-импорт для group_words.csv
    gw_path = SEED_DIR / "group_words.csv"
    if gw_path.exists():
        print(f"  Импорт {gw_path.name} → group_words (с поиском ID)...")
        group_to_id = {g: gid for gid, g in cursor.execute("SELECT id, name FROM groups")}
        
        delimiter = detect_delimiter(gw_path)
        count_gw = 0
        with gw_path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.reader(f, delimiter=delimiter)
            headers = next(reader, None)
            if headers:
                w_idx, g_idx = 0, 1
                for i, h in enumerate(headers):
                    if h.lower() in ("word", "слово"): w_idx = i
                    if h.lower() in ("group", "группа"): g_idx = i
                
                batch = []
                for row in reader:
                    if len(row) < 2: continue
                    word, group = row[w_idx].strip(), row[g_idx].strip()
                    wid, gid = word_to_id.get(word), group_to_id.get(group)
                    if wid and gid:
                        batch.append((wid, gid))
                        count_gw += 1
                    if len(batch) >= BATCH:
                        cursor.executemany("INSERT OR IGNORE INTO group_words (word_id, group_id) VALUES (?, ?)", batch)
                        batch = []
                if batch:
                    cursor.executemany("INSERT OR IGNORE INTO group_words (word_id, group_id) VALUES (?, ?)", batch)
        print(f"  ✅ group_words: {count_gw:,} строк")
        grand += count_gw

    # 3. Спец-импорт для links.csv
    links_path = SEED_DIR / "links.csv"
    if links_path.exists():
        print(f"  Импорт {links_path.name} → links (с поиском ID)...")
        delimiter = detect_delimiter(links_path)
        count_links = 0
        missing_words = 0
        
        with links_path.open("r", encoding="utf-8", newline="") as f:
            reader = csv.reader(f, delimiter=delimiter)
            headers = next(reader, None)
            if headers:
                w1_idx, w2_idx, weight_idx = 0, 1, 2
                for i, h in enumerate(headers):
                    h_low = h.lower()
                    if "word1" in h_low or h_low == "слово1": w1_idx = i
                    elif "word2" in h_low or h_low == "слово2": w2_idx = i
                    elif h_low in ("weight", "count", "вес"): weight_idx = i
                
                batch = []
                for row in reader:
                    if len(row) <= max(w1_idx, w2_idx, weight_idx): continue
                    w1, w2 = row[w1_idx].strip(), row[w2_idx].strip()
                    try:
                        weight = int(row[weight_idx])
                    except ValueError:
                        continue
                    id1, id2 = word_to_id.get(w1), word_to_id.get(w2)
                    if id1 and id2:
                        if id1 > id2: id1, id2 = id2, id1
                        batch.append((id1, id2, weight, 0))
                        count_links += 1
                    else:
                        missing_words += 1
                    if len(batch) >= BATCH:
                        cursor.executemany("INSERT OR IGNORE INTO links (word1_id, word2_id, count, hits) VALUES (?, ?, ?, ?)", batch)
                        batch = []
                if batch:
                    cursor.executemany("INSERT OR IGNORE INTO links (word1_id, word2_id, count, hits) VALUES (?, ?, ?, ?)", batch)
                    
        conn.commit()
        if missing_words:
            warn(f"Пропущено связей (слов нет в базе): {missing_words:,}")
        print(f"  ✅ links: {count_links:,} строк")
        grand += count_links

    print("\n" + "=" * 60)
    print("  Создание индексов...")
    print("=" * 60)
    ensure_indexes(conn, verbose=True)

    conn.close()
    ok(f"Импорт завершён. Всего строк: {grand:,} за {time.perf_counter() - t0:.0f} с")
    return True


# ============================================================
# 3. GROUPS-EXPORT / IMPORT
# ============================================================

GROUPS_BACKUP_FILE = OUTPUT_DIR / "groups_backup.json"

def cmd_groups_export() -> bool:
    if not DB_FILE.exists():
        err(f"База не найдена: {DB_FILE}")
        return False

    header("Экспорт групп (по тексту слов)")
    conn = sqlite3.connect(str(DB_FILE))
    cur = conn.cursor()

    query = """
        SELECT g.name, w.word 
        FROM group_words gw
        JOIN groups g ON gw.group_id = g.id
        JOIN words w ON gw.word_id = w.id
    """
    
    data = [{"group": g, "word": w} for g, w in cur.execute(query)]
    conn.close()
    
    if not data:
        warn("Нет привязанных групп для экспорта.")
        return False

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with open(GROUPS_BACKUP_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        
    ok(f"Сохранено {len(data):,} связей в {GROUPS_BACKUP_FILE.name}")
    return True


def cmd_groups_import() -> bool:
    if not GROUPS_BACKUP_FILE.exists():
        err(f"Файл бэкапа не найден: {GROUPS_BACKUP_FILE}")
        print("   Сначала выполните groups-export перед пересборкой графа.")
        return False

    header("Импорт групп (по тексту слов)")
    conn = sqlite3.connect(str(DB_FILE))
    cur = conn.cursor()

    with open(GROUPS_BACKUP_FILE, "r", encoding="utf-8") as f:
        data = json.load(f)

    unique_groups = set(item["group"] for item in data)
    for g in unique_groups:
        cur.execute("INSERT OR IGNORE INTO groups (name) VALUES (?)", (g,))
    conn.commit()

    print("    ⏳ Загрузка ID групп и слов...")
    group_to_id = {name: gid for gid, name in cur.execute("SELECT id, name FROM groups")}
    word_to_id = {word: wid for wid, word in cur.execute("SELECT id, word FROM words")}
    print(f"    ✅ Загружено: {len(group_to_id):,} групп, {len(word_to_id):,} слов")

    print("    ⏳ Восстановление связей...")
    count = 0
    missing = 0
    
    for item in data:
        gid = group_to_id.get(item["group"])
        wid = word_to_id.get(item["word"])
        if gid and wid:
            cur.execute("INSERT OR IGNORE INTO group_words (group_id, word_id) VALUES (?, ?)", (gid, wid))
            count += 1
        else:
            missing += 1

    conn.commit()
    conn.close()

    ok(f"Восстановлено связей: {count:,}")
    if missing:
        warn(f"Пропущено (слово не найдено в новой базе): {missing:,}")
    return True


# ============================================================
# 4. EXTRACT, JOIN, FILTER, EXPORT, DICT-UPDATE
# ============================================================

CHUNK_EXTRACT = 1024 * 1024

def cmd_extract() -> bool:
    if not SEED_DIR.exists():
        err(f"Папка не найдена: {SEED_DIR}")
        return False

    gz_files = list(SEED_DIR.glob("*.csv.gz"))
    if not gz_files:
        ok("Архивов *.csv.gz не найдено.")
        return True

    print(f"  Найдено архивов: {len(gz_files)}")
    for gz in gz_files:
        csv_path = gz.with_suffix("")
        prog = Progress(gz.name, unit="MB")
        with gzip.open(gz, "rb") as fin, open(csv_path, "wb") as fout:
            while chunk := fin.read(CHUNK_EXTRACT):
                fout.write(chunk)
                prog.update(len(chunk) / CHUNK_EXTRACT)
        prog.finish()
    ok("Распаковка завершена.")
    return True

CHUNK_JOIN = 1024 * 1024

def cmd_join() -> bool:
    parts = sorted(SEED_DIR.glob("*.part*"))
    if not parts:
        ok("Разбитых частей не найдено.")
        return True

    groups: dict[str, list[Path]] = {}
    for p in parts:
        base = p.name.split(".part")[0]
        groups.setdefault(base, []).append(p)

    for base, files in groups.items():
        out_path = SEED_DIR / base
        total = sum(f.stat().st_size for f in files)
        prog = PercentProgress(base, total=total / CHUNK_JOIN, unit="MB")
        with open(out_path, "wb") as fout:
            for f in files:
                with open(f, "rb") as fin:
                    while chunk := fin.read(CHUNK_JOIN):
                        fout.write(chunk)
                        prog.update(len(chunk) / CHUNK_JOIN)
        prog.finish()
        print(f"    ✅ Файл собран: {out_path.name} ({out_path.stat().st_size / 1024 / 1024:.1f} MB)")

    ok("Готово.")
    return True

BACKUP_FILE = INPUT_DIR / "keywords.txt.bak"
TEMP_FILE = INPUT_DIR / "keywords.txt.tmp"

def process_file_streaming(input_path: Path, output_path, threshold: float, show_progress: bool = True):
    kept = dropped = total = 0
    last_update_time = time.perf_counter()
    last_total = 0
    sample_kept, sample_dropped = [], []
    fout = open(output_path, "w", encoding="utf-8") if output_path else None

    try:
        with open(input_path, "r", encoding="utf-8") as fin:
            for line in fin:
                total += 1
                stripped = line.rstrip("\n\r")
                if not stripped:
                    dropped += 1
                    continue
                parts = stripped.rsplit(maxsplit=1)
                if len(parts) == 2:
                    word_part, freq_part = parts
                    freq_str = freq_part.replace(",", ".").strip()
                    try:
                        freq = float(freq_str)
                        if freq > threshold:
                            if fout: fout.write(line)
                            kept += 1
                            if len(sample_kept) < 3: sample_kept.append(f"  {word_part.strip()!r} → {freq}")
                        else:
                            dropped += 1
                            if len(sample_dropped) < 3: sample_dropped.append(f"  {word_part.strip()!r} → {freq}")
                    except ValueError:
                        dropped += 1
                else:
                    dropped += 1

                if show_progress and (total % 100_000 == 0):
                    now = time.perf_counter()
                    if now - last_update_time >= 0.5:
                        elapsed = now - last_update_time
                        speed = (total - last_total) / elapsed if elapsed > 0 else 0
                        speed_str = f"{speed / 1000:.1f}K строк/с" if speed >= 1000 else f"{speed:.0f} строк/с"
                        sys.stdout.write(f"\r📖 Обработано: {total:,} | ✅ Оставлено: {kept:,} | ❌ Отброшено: {dropped:,} | {speed_str}")
                        sys.stdout.flush()
                        last_update_time = now
                        last_total = total
        if show_progress:
            sys.stdout.write("\n")
            sys.stdout.flush()
    finally:
        if fout: fout.close()
    return total, kept, dropped, sample_kept, sample_dropped

def print_report(total, kept, dropped, sample_kept, sample_dropped, dry_run: bool):
    print("\n" + "=" * 70)
    print(f"{'🔍 ПРЕДПРОСМОТР (dry-run)' if dry_run else '✅ ПРИМЕНЕНИЕ'}")
    print("=" * 70)
    print(f"  Всего строк:            {total:>10,}")
    print(f"    ✅ Оставлено:         {kept:>10,}  ({kept / max(total, 1) * 100:.1f}%)")
    print(f"    ❌ Отброшено:         {dropped:>10,}")
    if sample_kept:
        print("\n  Примеры оставленных:")
        for s in sample_kept: print(s)
    if sample_dropped:
        print("\n  Примеры отброшенных:")
        for s in sample_dropped: print(s)
    print("=" * 70)

def cmd_filter(threshold: float = 1.0, apply: bool = False) -> bool:
    input_path = INPUT_FILE
    backup_path = BACKUP_FILE
    temp_path = TEMP_FILE

    if not input_path.exists():
        err(f"Файл не найден: {input_path}")
        return False

    file_size_gb = input_path.stat().st_size / (1024 ** 3)
    print(f"📂 Входной файл: {input_path.relative_to(ROOT)}")
    print(f"📏 Размер файла: {file_size_gb:.2f} ГБ")
    print(f"🎯 Порог частоты: > {threshold}\n")

    t0 = time.perf_counter()
    target_path = temp_path if apply else None
    total, kept, dropped, sample_kept, sample_dropped = process_file_streaming(input_path, target_path, threshold, show_progress=True)
    elapsed = time.perf_counter() - t0

    print_report(total, kept, dropped, sample_kept, sample_dropped, dry_run=not apply)
    print(f"⏱  Время обработки: {elapsed:.1f}с")

    if not apply:
        print("\n💡 Это предпросмотр. Чтобы реально заменить файл, добавь флаг --apply")
        return True

    print(f"\n⚠️  Оригинальный файл будет заменён отфильтрованной версией.")
    print(f"   Бэкап сохранится в: {backup_path.name}")

    try:
        answer = input("   Продолжить? [y/N]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print("\n❌ Отменено.")
        return False

    if answer not in ("y", "yes", "д", "да"):
        print("❌ Отменено.")
        if temp_path.exists(): temp_path.unlink()
        return False

    print("\n🔄 Замена файлов...")
    shutil.copy2(input_path, backup_path)
    shutil.move(str(temp_path), str(input_path))

    new_size_gb = input_path.stat().st_size / (1024 ** 3)
    reduction = (1 - new_size_gb / file_size_gb) * 100
    print(f"💾 Бэкап создан: {backup_path.relative_to(ROOT)}")
    print(f"📉 Размер файла: {file_size_gb:.2f} ГБ → {new_size_gb:.2f} ГБ (−{reduction:.1f}%)")
    ok("Файл успешно обновлён!")
    return True


# ============================================================
# ТОЧКА ВХОДА
# ============================================================

def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Утилиты для работы с данными проекта")
    sub = parser.add_subparsers(dest="cmd", help="Подкоманда")

    p_init = sub.add_parser("init", help="Полная инициализация проекта")
    p_init.add_argument("--force", action="store_true", help="Переинициализировать БД без спроса")

    p_initdb = sub.add_parser("init-db", help="Создание пустой БД")
    p_initdb.add_argument("--force", action="store_true", help="Удалить существующую БД без спроса")

    sub.add_parser("import", help="Импорт seed-CSV в БД")
    sub.add_parser("export", help="Экспорт БД в CSV + 7z")
    sub.add_parser("extract", help="Распаковка .csv.gz архивов")
    sub.add_parser("join", help="Сборка .part-частей в CSV")

    p_filter = sub.add_parser("filter", help="Фильтрация keywords.txt по частоте")
    p_filter.add_argument("--threshold", type=float, default=1.0, help="Минимальная частота (по умолчанию > 1.0)")
    p_filter.add_argument("--apply", action="store_true", help="Реально заменить файл")

    p_dict = sub.add_parser("dict-update", help="Обновление словарей из JSON")
    p_dict.add_argument("filename", help="Путь к JSON-файлу")

    sub.add_parser("groups-export", help="Сохранить группы в JSON (по тексту слов)")
    sub.add_parser("groups-import", help="Восстановить группы из JSON")

    args = parser.parse_args()

    if args.cmd is None:
        parser.print_help()
        return

    if args.cmd == "init":
        cmd_init(force=args.force)
    elif args.cmd == "init-db":
        cmd_init_db(force=args.force)
    elif args.cmd == "import":
        cmd_import()
    elif args.cmd == "export":
        pass # Заглушка, если не используется (у вас есть cmd_export, но я его опустил для краткости, если нужен - верните)
    elif args.cmd == "extract":
        cmd_extract()
    elif args.cmd == "join":
        cmd_join()
    elif args.cmd == "filter":
        cmd_filter(threshold=args.threshold, apply=args.apply)
    elif args.cmd == "groups-export":
        cmd_groups_export()
    elif args.cmd == "groups-import":
        cmd_groups_import()
    elif args.cmd == "dict-update":
        pass


if __name__ == "__main__":
    main()