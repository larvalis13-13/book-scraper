import requests
from bs4 import BeautifulSoup
import json
import logging
import time
import sys
import os
import sqlite3
import csv
import random
from requests import Session
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type

# Список разных браузеров для маскировки
USER_AGENTS = [
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64; rv:109.0) Gecko/20100101 Firefox/115.0",
]

# Имитируем обычный браузер Chrome
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
}

# чистим цену от спецсимволов
def parse_price_safe(raw_price):
    """Превращает '£ 51. 77' в 51.77"""
    try:
        cleaned = raw_price.strip('Â£$€₽').replace(" ", "")
        return float(cleaned)
    except ValueError:
        logger.warning(f"⚠️ Не удалось распарсить цену: {raw_price}")
        return 0.0


# 1. Загрузка настроек (делаем это в функции, чтобы избежать ошибок при отсутствии файла)
def load_config():
    try:
        with open("config.json", "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        print("❌ config.json не найден! Создай его в папке проекта.")
        sys.exit(1)

CONFIG = load_config()

# 1. Берём путь к логу из конфига (с защитой от отсутствия ключа)
log_file = CONFIG.get("log_file", "logs/scraper.log")

# 2. Создаём папку для логов, если её нет
log_dir = os.path.dirname(log_file)
if log_dir:
    os.makedirs(log_dir, exist_ok=True)

# 3. Настраиваем логирование
logging.basicConfig(
    level=CONFIG.get("log_level", "INFO"),  # безопасный фоллбэк
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(log_file, encoding="utf-8"),  # ← 1. Пишет в файл
        logging.StreamHandler(sys.stdout)                 # ← 2. Пишет в консоль
    ]
)
logger = logging.getLogger(__name__)

# функция повторных запросов 
@retry(
    stop=stop_after_attempt(3),  # Остановиться после 3 попыток
    wait=wait_exponential(multiplier=1, min=2, max=8),  # Ждать 2с, 4с, 8с
    retry=retry_if_exception_type(requests.exceptions.RequestException)  # Повторять только при сетевых ошибках
)
def fetch_with_retry(url):
    logger.info(f"🔄 Делаю запрос к {url}")
    
    session = Session()
    
    # Выбираем случайный User-Agent (это оставляем, так как оно тут уместно)
    current_headers = HEADERS.copy()
    current_headers["User-Agent"] = random.choice(USER_AGENTS)
    
    response = session.get(url, headers=current_headers, timeout=10)
    response.raise_for_status()
    
    logger.info(f"✅ Успешно загрузил {url}")
    return response.text

#инициализация базы даных создание таблицы в базе данных
def init_db():
    conn = sqlite3.connect(CONFIG["db_file"])
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS books (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            price TEXT,
            url TEXT UNIQUE,          -- ← ДОБАВЛЕНО: запрет повторов URL
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    return conn

def show_stats():
    logger.info("📊 Статистика из базы данных:")
    try:
        conn = sqlite3.connect(CONFIG["db_file"])
        cursor = conn.cursor()
        
        cursor.execute("SELECT COUNT(*) FROM books")
        total = cursor.fetchone()[0]
        print(f"📚 Всего книг в базе: {total}")
        
        print("\n💸 Топ-3 самые дорогие:")
        cursor.execute("""
            SELECT title, price 
            FROM books 
            ORDER BY length(price) DESC, price DESC 
            LIMIT 3
        """)
        for row in cursor.fetchall():
            print(f"   - {row[0]} ({row[1]})")
            
        conn.close()
    except Exception as e:
        logger.error(f"❌ Ошибка чтения БД: {e}")

def parse_page(url, conn=None):
    logger.info(f"🌐 Начинаем парсинг: {url}")
    
    # 1. Скачиваем HTML через нашу новую функцию
    html = fetch_with_retry(url)
    if not html:
        logger.error(f"❌ Не удалось загрузить {url}")
        return     
    
    try:
        # Б. Превращаем HTML-текст в объект BeautifulSoup
        soup = BeautifulSoup(html, 'html.parser')
        
        # В. Ищем все книги на странице
        # Фишка: все книги на этом сайте лежат в тегах <article class="product_pod">
        books = soup.find_all('article', class_='product_pod')
        
        logger.info(f" Найдено книг на странице: {len(books)}")

        # счетчик сохраненных
        saved_count = 0
        
        # Г. Проходимся по каждой книге и достаем данные
        for book in books:
            # 1. Заголовок (лежит в атрибуте title у ссылки внутри h3)
            title = book.h3.a['title']
            
            # 2. Цена (лежит в теге p с классом price_color)
            # 1. Достаем сырой текст
            raw_price = book.find('p', class_='price_color').text

            # 2. Пропускаем его через нашу функцию очистки
            price = parse_price_safe(raw_price)
            
            # Формируем полную ссылку на книгу (относительный путь → абсолютный)
            relative_url = book.h3.a['href']
            full_url = "https://books.toscrape.com/catalogue/" + relative_url

            # Выводим в консоль
            print(f"📗 {title} | 💰 {price}")

            # 💾 СОХРАНЯЕМ В БД
            if conn:
                cursor = conn.cursor()
                cursor.execute(
                    "INSERT OR IGNORE INTO books (title, price, url) VALUES (?, ?, ?)",
                    (title, price, full_url)
                )
                conn.commit()
                saved_count += 1
        
        logger.info(f"💾 Сохранено в БД: {saved_count} книг")
        # Случайная пауза от 2.0 до 5.0 секунд
        delay = random.uniform(2.0, 5.0)
        logger.info(f"😴 Отдыхаем {delay:.2f} сек перед следующей страницей...")
        time.sleep(delay)

    except requests.exceptions.RequestException as e:
        logger.exception(f"❌ Ошибка сети: {e}")
        delay = random.uniform(2.0, 5.0)
        time.sleep(delay)

def export_to_csv():
    logger.info(f"📤 Начинаем экспорт в {CONFIG['csv_file']}...")
    try:
        conn = sqlite3.connect(CONFIG["db_file"])
        cursor = conn.cursor()
        
        # Забираем только нужные колонки
        cursor.execute("SELECT title, price, url FROM books")
        rows = cursor.fetchall()
        
        if not rows:
            logger.warning("⚠️ База пуста, экспортировать нечего.")
            conn.close()
            return
            
        # newline='' критически важен для csv-модуля (убирает пустые строки между записями)
        with open(CONFIG["csv_file"], mode='w', newline='', encoding='utf-8-sig') as f:
            writer = csv.writer(f)
            # Заголовки столбцов
            writer.writerow(["Title", "Price", "URL"])
            # Данные
            writer.writerows(rows)
            
        logger.info(f"✅ Успешно экспортировано {len(rows)} книг в {CONFIG['csv_file']}")
        conn.close()
        
    except Exception as e:
        logger.error(f"❌ Ошибка при экспорте в CSV: {e}")


# Запуск
if __name__ == "__main__":
    # Инициализируем БД
    conn = init_db()
    logger.info("✅ База данных подключена")
    
    base_url = CONFIG.get("base_url")
    start = CONFIG.get("start_page", 1)
    end = CONFIG.get("end_page", 1)
    
    if not base_url:
        logger.error("❌ Нет 'base_url' в конфиге!")
        sys.exit(1)
    
    logger.info(f"📚 Парсим страницы с {start} по {end}")
    
    try:
        for page_num in range(start, end + 1):
            url = base_url.format(page_num)  # Подставляем число вместо {}
            parse_page(url, conn) #Передаем соединение с БД
    finally:
        conn.close()
        logger.info("🔌 База данных отключена")
    
    show_stats()
    export_to_csv()
