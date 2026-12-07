"""
Анализ семантических хвостов (core_builder.py).
Учитывает связи в обе стороны (id1 и id2), группы слов из БД
и выводит один CSV с обоснованием для каждого слова.
"""
import csv
import sqlite3
import sys
import time
import yaml

from common import (
    ROOT,
    CORE_CONFIG_FILE,
    DB_FILE,
    START_WORDS_FILE,
    CORE_OUTPUT_CSV,
)

# ============================================================
# КОНФИГ
# ============================================================

def load_config() -> dict:
    if not CORE_CONFIG_FILE.exists():
        return {}
    with open(CORE_CONFIG_FILE, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}

def get_enabled_groups(config: dict) -> set:
    """Возвращает множество (set) названий включенных групп."""
    cb = config.get("core_builder", {})
    mg = cb.get("mark_groups", {})
    
    if not mg.get("enabled", True):
        return set()

    groups_cfg = mg.get("groups", {})
    enabled = set()
    
    for category_name, category_value in groups_cfg.items():
        if isinstance(category_value, dict):
            for group_name, is_enabled in category_value.items():
                if is_enabled is True:
                    enabled.add(group_name)
        elif category_value is True:
            enabled.add(category_name)
                
    return enabled

# ============================================================
# ГРУППЫ ИЗ БД
# ============================================================

def get_group_map(cur) -> dict:
    groups = {}
    query = """
        SELECT gw.word_id, g.name 
        FROM group_words gw
        JOIN groups g ON g.id = gw.group_id
    """
    for word_id, group_name in cur.execute(query):
        if word_id not in groups:
            groups[word_id] = set()
        groups[word_id].add(group_name)
    return groups

# ============================================================
# ОСНОВНАЯ ЛОГИКА
# ============================================================

def run():
    if not DB_FILE.exists():
        print(f"❌ База данных не найдена: {DB_FILE}")
        return
    if not START_WORDS_FILE.exists():
        print(f"❌ Файл стартовых слов не найден: {START_WORDS_FILE}")
        return

    config = load_config()
    cb_config = config.get("core_builder", {})
    
    max_freq = cb_config.get("max_freq", 10_000_000)
    min_freq = cb_config.get("min_freq", 1_000)
    enabled_groups = get_enabled_groups(config)

    with open(START_WORDS_FILE, "r", encoding="utf-8") as f:
        start_words = [line.strip() for line in f if line.strip()]

    if not start_words:
        print("❌ Файл start_words.txt пуст.")
        return

    print("=" * 70)
    print("🔍 АНАЛИЗ СЕМАНТИЧЕСКИХ ХВОСТОВ")
    print("=" * 70)
    print(f"  Стартовых слов: {len(start_words)}")
    print(f"  Порог хабов (max_freq): {max_freq:,}")
    print(f"  Порог мусора (min_freq): {min_freq:,}")
    
    if enabled_groups:
        groups_list = list(enabled_groups)
        groups_str = ", ".join(groups_list[:5])
        if len(groups_list) > 5:
            groups_str += f" и ещё {len(groups_list) - 5}..."
        print(f"  Включенные группы: {groups_str}")
    else:
        print("  Группы: отключены (только по частотности)")
        
    print("=" * 70)

    conn = sqlite3.connect(DB_FILE)
    conn.execute("PRAGMA cache_size = -100000")
    conn.execute("PRAGMA synchronous = OFF")
    cur = conn.cursor()

    print("  ⏳ Проверка индексов...")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_words_word ON words(word)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_links_word1 ON links(word1_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_links_word2 ON links(word2_id)")
    conn.commit()
    print("  ✅ Индексы готовы.")

    if enabled_groups:
        print("  ⏳ Загрузка групп...")
        group_map = get_group_map(cur)
        print(f"  ✅ Загружено слов с группами: {len(group_map):,}")
    else:
        group_map = {}

    results = []
    total_processed = 0
    t0 = time.perf_counter()

    for idx, start_word in enumerate(start_words, 1):
        row = cur.execute("SELECT id FROM words WHERE word = ?", (start_word,)).fetchone()
        if not row:
            print(f"  [{idx}/{len(start_words)}] {start_word:<20} [пропуск — нет в БД]")
            continue
        
        start_id = row[0]
        
        # Убираем дубликаты через GROUP BY
        query = """
            SELECT 
                w.id, 
                w.word, 
                w.count,
                MAX(l.count) as link_weight
            FROM (
                SELECT word2_id as neighbor_id, count FROM links WHERE word1_id = ?
                UNION ALL
                SELECT word1_id as neighbor_id, count FROM links WHERE word2_id = ?
            ) l
            JOIN words w ON l.neighbor_id = w.id
            GROUP BY w.id
            ORDER BY w.count DESC
        """
        neighbors = cur.execute(query, (start_id, start_id)).fetchall()
        
        if not neighbors:
            print(f"  [{idx}/{len(start_words)}] {start_word:<20} (связей нет)")
            continue

        # 1. Добавляем само стартовое слово
        results.append([start_word, "", 0, "Стартовое слово"])

        # 2. Добавляем соседей с новой логикой
        for word_id, word, count, link_weight in neighbors:
            reason = ""
            
            # СНАЧАЛА проверяем частотность
            if count > max_freq:
                reason = f"Хаб (слишком общий, > {max_freq:,})"
            elif count < min_freq:
                reason = f"Мусор (слишком редкий, < {min_freq:,})"
            else:
                # Если частотность в норме, ТОГДА проверяем группы
                is_bad_group = False
                if enabled_groups and word_id in group_map:
                    word_groups = group_map[word_id]
                    for g in word_groups:
                        if g in enabled_groups:
                            reason = f"Минус по группе: {g}"
                            is_bad_group = True
                            break
                
                # Если в группу не попало — значит, целевое
                if not is_bad_group:
                    reason = "Целевое (в объявления)"

            results.append(["", word, count, reason])
            total_processed += 1

        print(f"  [{idx}/{len(start_words)}] {start_word:<20} | хвостов: {len(neighbors):,}")

    conn.close()

    # ФИНАЛЬНАЯ СОРТИРОВКА
    # Разбиваем на блоки по стартовому слову
    final_results = []
    current_start = None
    block = []

    for row in results:
        if row[3] == "Стартовое слово":
            if current_start is not None:
                # Сортируем текущий блок
                block.sort(key=lambda x: (
                    0 if x[3].startswith("Целевое") else 
                    1 if x[3].startswith("Хаб") else 
                    2 if x[3].startswith("Мусор") else 
                    3 if x[3].startswith("Минус по группе") else 4,
                    -x[2]
                ))
                final_results.append([current_start, "", 0, "Стартовое слово"])
                final_results.extend(block)
            
            current_start = row[0]
            block = []
        else:
            block.append(row)

    if current_start is not None:
        block.sort(key=lambda x: (
            0 if x[3].startswith("Целевое") else 
            1 if x[3].startswith("Хаб") else 
            2 if x[3].startswith("Мусор") else 
            3 if x[3].startswith("Минус по группе") else 4,
            -x[2]
        ))
        final_results.append([current_start, "", 0, "Стартовое слово"])
        final_results.extend(block)

    # Сохраняем в CSV
    CORE_OUTPUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    with open(CORE_OUTPUT_CSV, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["Стартовое слово", "Связанное слово", "Частотность (count)", "Обоснование"])
        writer.writerows(final_results)

    elapsed = time.perf_counter() - t0
    print("=" * 70)
    print(f"✅ Готово! Время: {elapsed:.1f} сек")
    print(f"   Всего строк в отчёте: {total_processed:,}")
    print(f"   Файл: {CORE_OUTPUT_CSV}")
    print("=" * 70)

if __name__ == "__main__":
    run()