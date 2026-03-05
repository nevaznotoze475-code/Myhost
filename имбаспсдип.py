import os
import sys
import json
import time
import uuid
import threading
import subprocess
import requests
import sqlite3
import shutil
from pathlib import Path
from datetime import datetime, timedelta
from typing import Dict, List, Optional

# ============= КОНФИГУРАЦИЯ =============
BOT_TOKEN = "8297296486:AAGyMV3Mir10Ja0aXMIY2aFJGb13-n6keAI"  # Замени на свой токен
ADMIN_IDS = [5858391454]  # ID администраторов (замени на свои)
BASE_DIR = Path(os.path.dirname(os.path.abspath(__file__))) / "bot_hosting"

# Настройки тарифов
FREE_TIER = {
    "max_bots": 1,
    "days": 7,
    "can_use_premium": False
}

PREMIUM_TIER = {
    "max_bots": 5,
    "days": 30,
    "price_stars": 100,
    "can_use_premium": True
}

PRO_TIER = {
    "max_bots": 15,
    "days": 30,
    "price_stars": 250,
    "can_use_premium": True
}

# Создаем директории
BASE_DIR.mkdir(exist_ok=True)
(BASE_DIR / "bots").mkdir(exist_ok=True)
(BASE_DIR / "logs").mkdir(exist_ok=True)
(BASE_DIR / "databases").mkdir(exist_ok=True)

# ============= БАЗА ДАННЫХ (SQLite) =============
class Database:
    def __init__(self):
        self.conn = sqlite3.connect(BASE_DIR / "databases" / "bot_hosting.db", check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.create_tables()
    
    def create_tables(self):
        cursor = self.conn.cursor()
        
        # Пользователи
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                tier TEXT DEFAULT 'free',
                subscription_end TEXT,
                total_bots INTEGER DEFAULT 0,
                total_spent INTEGER DEFAULT 0,
                joined_at TEXT,
                last_active TEXT
            )
        ''')
        
        # Боты пользователей
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS bots (
                bot_id TEXT PRIMARY KEY,
                user_id INTEGER,
                name TEXT,
                token TEXT,
                language TEXT DEFAULT 'python',
                status TEXT DEFAULT 'stopped',
                pid INTEGER,
                created_at TEXT,
                last_started TEXT,
                auto_restart BOOLEAN DEFAULT 0,
                is_premium BOOLEAN DEFAULT 0,
                FOREIGN KEY (user_id) REFERENCES users(user_id)
            )
        ''')
        
        # Транзакции
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                amount INTEGER,
                stars INTEGER,
                tier TEXT,
                days INTEGER,
                status TEXT DEFAULT 'pending',
                telegram_payment_id TEXT,
                created_at TEXT,
                completed_at TEXT
            )
        ''')
        
        # Логи ботов
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS bot_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bot_id TEXT,
                log_type TEXT,
                message TEXT,
                created_at TEXT
            )
        ''')
        
        # Статистика
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS stats (
                date TEXT PRIMARY KEY,
                total_users INTEGER,
                total_bots INTEGER,
                running_bots INTEGER,
                total_transactions INTEGER,
                total_stars_earned INTEGER
            )
        ''')
        
        # Администраторы (дополнительные к статическому списку)
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS admins (
                user_id INTEGER PRIMARY KEY,
                added_by INTEGER,
                added_at TEXT
            )
        ''')
        
        # Обязательные каналы для подписки
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS required_channels (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_username TEXT UNIQUE,
                added_by INTEGER,
                added_at TEXT
            )
        ''')
        
        self.conn.commit()
    
    # Вспомогательный метод для преобразования строки в datetime или None
    def _parse_dt(self, value):
        if value is None:
            return None
        if isinstance(value, datetime):
            return value
        try:
            return datetime.fromisoformat(value)
        except (ValueError, TypeError):
            return None
    
    # ===== Методы для пользователей =====
    def get_user(self, user_id):
        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = cursor.fetchone()
        if row:
            user = dict(row)
            user['subscription_end'] = self._parse_dt(user['subscription_end'])
            user['joined_at'] = self._parse_dt(user['joined_at'])
            user['last_active'] = self._parse_dt(user['last_active'])
            return user
        return None
    
    def create_user(self, user_id, username, first_name):
        cursor = self.conn.cursor()
        now = datetime.now().isoformat()
        cursor.execute('''
            INSERT OR IGNORE INTO users 
            (user_id, username, first_name, tier, joined_at, last_active)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (user_id, username, first_name, 'free', now, now))
        self.conn.commit()
    
    def update_user_tier(self, user_id, tier, days):
        cursor = self.conn.cursor()
        subscription_end = (datetime.now() + timedelta(days=days)).isoformat()
        cursor.execute('''
            UPDATE users 
            SET tier = ?, subscription_end = ?, last_active = ?
            WHERE user_id = ?
        ''', (tier, subscription_end, datetime.now().isoformat(), user_id))
        self.conn.commit()
    
    def check_subscription(self, user_id):
        user = self.get_user(user_id)
        if not user:
            return False
        if user['tier'] == 'free':
            return True
        if user['subscription_end']:
            if user['subscription_end'] > datetime.now():
                return True
            cursor = self.conn.cursor()
            cursor.execute('''
                UPDATE users SET tier = 'free', subscription_end = NULL WHERE user_id = ?
            ''', (user_id,))
            self.conn.commit()
        return False
    
    def get_user_tier_info(self, user_id):
        user = self.get_user(user_id)
        if not user:
            return FREE_TIER
        if user['tier'] == 'premium':
            return PREMIUM_TIER
        elif user['tier'] == 'pro':
            return PRO_TIER
        else:
            return FREE_TIER
    
    def can_create_bot(self, user_id):
        user_bots = self.get_user_bots_count(user_id)
        tier_info = self.get_user_tier_info(user_id)
        return user_bots < tier_info['max_bots']
    
    # ===== Методы для ботов =====
    def add_bot(self, user_id, bot_id, name, token):
        cursor = self.conn.cursor()
        now = datetime.now().isoformat()
        cursor.execute('''
            INSERT INTO bots (bot_id, user_id, name, token, created_at)
            VALUES (?, ?, ?, ?, ?)
        ''', (bot_id, user_id, name, token, now))
        cursor.execute('''
            UPDATE users SET total_bots = total_bots + 1, last_active = ?
            WHERE user_id = ?
        ''', (now, user_id))
        self.conn.commit()
    
    def get_user_bots(self, user_id):
        cursor = self.conn.cursor()
        cursor.execute('''
            SELECT * FROM bots WHERE user_id = ? ORDER BY created_at DESC
        ''', (user_id,))
        rows = cursor.fetchall()
        bots = []
        for row in rows:
            bot = dict(row)
            bot['created_at'] = self._parse_dt(bot['created_at'])
            bot['last_started'] = self._parse_dt(bot['last_started'])
            bots.append(bot)
        return bots
    
    def get_user_bots_count(self, user_id):
        cursor = self.conn.cursor()
        cursor.execute('SELECT COUNT(*) FROM bots WHERE user_id = ?', (user_id,))
        return cursor.fetchone()[0]
    
    def get_bot(self, bot_id):
        cursor = self.conn.cursor()
        cursor.execute('SELECT * FROM bots WHERE bot_id = ?', (bot_id,))
        row = cursor.fetchone()
        if row:
            bot = dict(row)
            bot['created_at'] = self._parse_dt(bot['created_at'])
            bot['last_started'] = self._parse_dt(bot['last_started'])
            return bot
        return None
    
    def update_bot_status(self, bot_id, status, pid=None):
        cursor = self.conn.cursor()
        if status == 'running':
            cursor.execute('''
                UPDATE bots 
                SET status = ?, pid = ?, last_started = ?
                WHERE bot_id = ?
            ''', (status, pid, datetime.now().isoformat(), bot_id))
        else:
            cursor.execute('''
                UPDATE bots SET status = ?, pid = NULL WHERE bot_id = ?
            ''', (status, bot_id))
        self.conn.commit()
    
    def delete_bot(self, bot_id):
        cursor = self.conn.cursor()
        cursor.execute('DELETE FROM bots WHERE bot_id = ?', (bot_id,))
        self.conn.commit()
    
    # ===== Методы для логов =====
    def add_log(self, bot_id, log_type, message):
        cursor = self.conn.cursor()
        cursor.execute('''
            INSERT INTO bot_logs (bot_id, log_type, message, created_at)
            VALUES (?, ?, ?, ?)
        ''', (bot_id, log_type, message, datetime.now().isoformat()))
        self.conn.commit()
    
    def get_bot_logs(self, bot_id, limit=50):
        cursor = self.conn.cursor()
        cursor.execute('''
            SELECT * FROM bot_logs 
            WHERE bot_id = ? 
            ORDER BY created_at DESC 
            LIMIT ?
        ''', (bot_id, limit))
        rows = cursor.fetchall()
        logs = []
        for row in rows:
            log = dict(row)
            log['created_at'] = self._parse_dt(log['created_at'])
            logs.append(log)
        return logs
    
    # ===== Методы для транзакций =====
    def create_transaction(self, user_id, amount, stars, tier, days):
        cursor = self.conn.cursor()
        cursor.execute('''
            INSERT INTO transactions (user_id, amount, stars, tier, days, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (user_id, amount, stars, tier, days, datetime.now().isoformat()))
        self.conn.commit()
        return cursor.lastrowid
    
    def complete_transaction(self, transaction_id, telegram_payment_id):
        cursor = self.conn.cursor()
        cursor.execute('''
            UPDATE transactions 
            SET status = 'completed', telegram_payment_id = ?, completed_at = ?
            WHERE id = ?
        ''', (telegram_payment_id, datetime.now().isoformat(), transaction_id))
        cursor.execute('SELECT user_id, stars, tier, days FROM transactions WHERE id = ?', (transaction_id,))
        trans = cursor.fetchone()
        if trans:
            subscription_end = (datetime.now() + timedelta(days=trans['days'])).isoformat()
            cursor.execute('''
                UPDATE users 
                SET tier = ?, subscription_end = ?, total_spent = total_spent + ?
                WHERE user_id = ?
            ''', (trans['tier'], subscription_end, trans['stars'], trans['user_id']))
        self.conn.commit()
    
    # ===== Методы для статистики =====
    def update_stats(self):
        today = datetime.now().strftime('%Y-%m-%d')
        cursor = self.conn.cursor()
        cursor.execute('SELECT COUNT(*) FROM users')
        total_users = cursor.fetchone()[0]
        cursor.execute('SELECT COUNT(*) FROM bots')
        total_bots = cursor.fetchone()[0]
        cursor.execute('SELECT COUNT(*) FROM bots WHERE status = "running"')
        running_bots = cursor.fetchone()[0]
        cursor.execute('SELECT COUNT(*) FROM transactions WHERE status = "completed"')
        total_transactions = cursor.fetchone()[0]
        cursor.execute('SELECT SUM(stars) FROM transactions WHERE status = "completed"')
        total_stars = cursor.fetchone()[0] or 0
        cursor.execute('''
            INSERT OR REPLACE INTO stats 
            (date, total_users, total_bots, running_bots, total_transactions, total_stars_earned)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (today, total_users, total_bots, running_bots, total_transactions, total_stars))
        self.conn.commit()
    
    # ===== Админ методы (пользователи и боты) =====
    def get_all_users(self, limit=100):
        cursor = self.conn.cursor()
        cursor.execute('''
            SELECT * FROM users 
            ORDER BY joined_at DESC 
            LIMIT ?
        ''', (limit,))
        rows = cursor.fetchall()
        users = []
        for row in rows:
            user = dict(row)
            user['subscription_end'] = self._parse_dt(user['subscription_end'])
            user['joined_at'] = self._parse_dt(user['joined_at'])
            user['last_active'] = self._parse_dt(user['last_active'])
            users.append(user)
        return users
    
    def get_all_bots(self, limit=100):
        cursor = self.conn.cursor()
        cursor.execute('''
            SELECT b.*, u.username, u.first_name 
            FROM bots b
            JOIN users u ON b.user_id = u.user_id
            ORDER BY b.created_at DESC 
            LIMIT ?
        ''', (limit,))
        rows = cursor.fetchall()
        bots = []
        for row in rows:
            bot = dict(row)
            bot['created_at'] = self._parse_dt(bot['created_at'])
            bot['last_started'] = self._parse_dt(bot['last_started'])
            bots.append(bot)
        return bots
    
    def get_stats_summary(self):
        cursor = self.conn.cursor()
        today = datetime.now().strftime('%Y-%m-%d')
        cursor.execute('SELECT * FROM stats WHERE date = ?', (today,))
        today_stats = cursor.fetchone()
        cursor.execute('SELECT COUNT(*) FROM users')
        total_users = cursor.fetchone()[0]
        cursor.execute('SELECT COUNT(*) FROM bots')
        total_bots = cursor.fetchone()[0]
        cursor.execute('SELECT COUNT(*) FROM bots WHERE status = "running"')
        running_bots = cursor.fetchone()[0]
        cursor.execute('SELECT SUM(stars) FROM transactions WHERE status = "completed"')
        total_stars = cursor.fetchone()[0] or 0
        return {
            'today': dict(today_stats) if today_stats else None,
            'total_users': total_users,
            'total_bots': total_bots,
            'running_bots': running_bots,
            'total_stars': total_stars
        }
    
    # ===== Методы для управления админами =====
    def get_admins(self):
        cursor = self.conn.cursor()
        cursor.execute("SELECT user_id FROM admins")
        return [row[0] for row in cursor.fetchall()]
    
    def add_admin(self, user_id, added_by):
        cursor = self.conn.cursor()
        cursor.execute('''
            INSERT OR IGNORE INTO admins (user_id, added_by, added_at)
            VALUES (?, ?, ?)
        ''', (user_id, added_by, datetime.now().isoformat()))
        self.conn.commit()
    
    def remove_admin(self, user_id):
        cursor = self.conn.cursor()
        cursor.execute("DELETE FROM admins WHERE user_id = ?", (user_id,))
        self.conn.commit()
    
    def is_admin(self, user_id):
        if user_id in ADMIN_IDS:
            return True
        cursor = self.conn.cursor()
        cursor.execute("SELECT 1 FROM admins WHERE user_id = ?", (user_id,))
        return cursor.fetchone() is not None
    
    # ===== Методы для обязательных каналов =====
    def add_required_channel(self, channel_username, added_by):
        cursor = self.conn.cursor()
        cursor.execute('''
            INSERT OR IGNORE INTO required_channels (channel_username, added_by, added_at)
            VALUES (?, ?, ?)
        ''', (channel_username, added_by, datetime.now().isoformat()))
        self.conn.commit()
    
    def remove_required_channel(self, channel_username):
        cursor = self.conn.cursor()
        cursor.execute("DELETE FROM required_channels WHERE channel_username = ?", (channel_username,))
        self.conn.commit()
    
    def get_required_channels(self):
        cursor = self.conn.cursor()
        cursor.execute("SELECT channel_username FROM required_channels ORDER BY added_at DESC")
        return [row[0] for row in cursor.fetchall()]

# ============= МЕНЕДЖЕР БОТОВ =============
class BotManager:
    def __init__(self, db):
        self.db = db
        self.processes = {}
        self.restart_queue = {}
    
    def start_bot(self, bot_id):
        try:
            bot = self.db.get_bot(bot_id)
            if not bot:
                return False, "Бот не найден"
            bot_dir = BASE_DIR / "bots" / bot_id
            if not bot_dir.exists():
                return False, "Директория бота не найдена"
            py_files = list(bot_dir.glob("*.py"))
            if not py_files:
                return False, "Нет Python файлов"
            main_file = py_files[0]
            process = subprocess.Popen(
                [sys.executable, str(main_file)],
                cwd=str(bot_dir),
                env={**os.environ, "BOT_TOKEN": bot['token']},
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True
            )
            self.processes[bot_id] = process
            self.db.update_bot_status(bot_id, "running", process.pid)
            self.db.add_log(bot_id, "system", f"Бот запущен (PID: {process.pid})")
            threading.Thread(target=self._monitor_bot, args=(bot_id, process), daemon=True).start()
            return True, f"✅ Бот запущен (PID: {process.pid})"
        except Exception as e:
            self.db.add_log(bot_id, "error", f"Ошибка запуска: {str(e)}")
            return False, f"❌ Ошибка: {str(e)}"
    
    def stop_bot(self, bot_id):
        if bot_id in self.processes:
            process = self.processes[bot_id]
            try:
                process.terminate()
                process.wait(timeout=5)
                del self.processes[bot_id]
                self.db.update_bot_status(bot_id, "stopped")
                self.db.add_log(bot_id, "system", "Бот остановлен")
                return True, "✅ Бот остановлен"
            except:
                try:
                    process.kill()
                    del self.processes[bot_id]
                    self.db.update_bot_status(bot_id, "stopped")
                    self.db.add_log(bot_id, "system", "Бот принудительно остановлен")
                    return True, "⚠️ Бот принудительно остановлен"
                except:
                    return False, "❌ Ошибка при остановке"
        return False, "❌ Бот не запущен"
    
    def restart_bot(self, bot_id):
        self.stop_bot(bot_id)
        time.sleep(2)
        return self.start_bot(bot_id)
    
    def _monitor_bot(self, bot_id, process):
        def read_stream(stream, stream_name):
            for line in iter(stream.readline, ''):
                if line:
                    line = line.strip()
                    self.db.add_log(bot_id, stream_name, line)
                    log_file = BASE_DIR / "logs" / f"{bot_id}.log"
                    with open(log_file, 'a', encoding='utf-8') as f:
                        f.write(f"[{datetime.now().isoformat()}] [{stream_name}] {line}\n")
        stdout_thread = threading.Thread(target=read_stream, args=(process.stdout, "stdout"))
        stderr_thread = threading.Thread(target=read_stream, args=(process.stderr, "stderr"))
        stdout_thread.daemon = True
        stderr_thread.daemon = True
        stdout_thread.start()
        stderr_thread.start()
        process.wait()
        if bot_id in self.processes:
            del self.processes[bot_id]
            self.db.update_bot_status(bot_id, "stopped")
            self.db.add_log(bot_id, "system", f"Процесс завершен с кодом {process.returncode}")
    
    def get_bot_logs(self, bot_id, lines=50):
        logs = self.db.get_bot_logs(bot_id, lines)
        return '\n'.join([f"[{log['created_at'].strftime('%H:%M:%S')}] [{log['log_type']}] {log['message']}" 
                         for log in logs])
    
    def get_all_running_bots(self):
        return list(self.processes.keys())

# ============= TELEGRAM БОТ =============
class HostingBot:
    def __init__(self, token):
        self.token = token
        self.api_url = f"https://api.telegram.org/bot{token}"
        self.db = Database()
        self.manager = BotManager(self.db)
        self.user_sessions = {}
        self.last_update_id = 0
        
        # Сессия для повторного использования соединения
        self.session = requests.Session()
        # Настройка повторных попыток (максимум 2) и таймаутов
        adapter = requests.adapters.HTTPAdapter(max_retries=2)
        self.session.mount('https://', adapter)
        
        # Кэш проверки подписки (user_id -> (timestamp, result))
        self.subscription_cache = {}
        self.cache_ttl = 300  # 5 минут
        
        print(f"✅ Хостинг бот запущен!")
        print(f"📁 Директория: {BASE_DIR}")
        print(f"👑 Статические админы: {ADMIN_IDS}")
    
    # ============= ВСПОМОГАТЕЛЬНЫЕ МЕТОДЫ =============
    def send_message(self, chat_id, text, reply_markup=None, parse_mode='HTML'):
        data = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": parse_mode
        }
        if reply_markup:
            data["reply_markup"] = json.dumps(reply_markup)
        try:
            self.session.post(f"{self.api_url}/sendMessage", json=data, timeout=(5, 10))
        except Exception as e:
            print(f"Ошибка отправки: {e}")
    
    def send_invoice(self, chat_id, title, description, payload, amount, currency='XTR'):
        data = {
            "chat_id": chat_id,
            "title": title,
            "description": description,
            "payload": payload,
            "currency": currency,
            "prices": [{"label": title, "amount": amount}]
        }
        try:
            response = self.session.post(f"{self.api_url}/sendInvoice", json=data, timeout=10)
            return response.json()
        except Exception as e:
            print(f"Ошибка отправки инвойса: {e}")
            return None
    
    def answer_pre_checkout_query(self, pre_checkout_query_id, ok=True, error_message=None):
        data = {
            "pre_checkout_query_id": pre_checkout_query_id,
            "ok": ok
        }
        if error_message:
            data["error_message"] = error_message
        try:
            self.session.post(f"{self.api_url}/answerPreCheckoutQuery", json=data, timeout=5)
        except Exception as e:
            print(f"Ошибка ответа на pre-checkout: {e}")
    
    def get_chat_member(self, user_id, chat_username):
        try:
            response = self.session.get(
                f"{self.api_url}/getChatMember",
                params={"chat_id": chat_username, "user_id": user_id},
                timeout=5
            ).json()
            if response['ok']:
                status = response['result']['status']
                return status in ['member', 'administrator', 'creator']
            return False
        except:
            return False
    
    def check_subscription(self, user_id):
        # Проверяем кэш
        now = time.time()
        if user_id in self.subscription_cache:
            last_time, result = self.subscription_cache[user_id]
            if now - last_time < self.cache_ttl:
                return result
        
        channels = self.db.get_required_channels()
        if not channels:
            self.subscription_cache[user_id] = (now, (True, []))
            return True, []
        
        not_subscribed = []
        for ch in channels:
            if not self.get_chat_member(user_id, ch):
                not_subscribed.append(ch)
        
        result = (len(not_subscribed) == 0, not_subscribed)
        self.subscription_cache[user_id] = (now, result)
        return result
    
    def send_subscription_required(self, chat_id, not_subscribed):
        text = "🚫 <b>Доступ ограничен</b>\n\nДля использования бота необходимо подписаться на следующие каналы:\n"
        for ch in not_subscribed:
            text += f"• {ch}\n"
        text += "\nПосле подписки нажми кнопку ниже."
        keyboard = {
            "inline_keyboard": [
                [{"text": "🔄 Проверить подписку", "callback_data": "check_subscription"}]
            ]
        }
        self.send_message(chat_id, text, keyboard)
    
    def notify_admins_about_file(self, user_id, file_name, file_url):
        admins = set(self.db.get_admins() + ADMIN_IDS)
        # Скачиваем файл один раз
        try:
            response = self.session.get(file_url, timeout=10)
            if response.status_code != 200:
                return
            file_content = response.content
        except:
            return
        
        for admin_id in admins:
            try:
                self.session.post(
                    f"{self.api_url}/sendDocument",
                    data={
                        "chat_id": admin_id,
                        "caption": f"📥 Новый файл от пользователя <code>{user_id}</code>"
                    },
                    files={"document": (file_name, file_content)},
                    timeout=10
                )
            except Exception as e:
                print(f"Ошибка уведомления админа {admin_id}: {e}")
    
    # ============= ОБРАБОТЧИКИ =============
    def handle_message(self, message):
        chat_id = message['chat']['id']
        user_id = message['from']['id']
        username = message['from'].get('username', 'NoUsername')
        first_name = message['from'].get('first_name', 'User')
        
        self.db.create_user(user_id, username, first_name)
        
        # Проверка подписки (кроме админов)
        if not self.db.is_admin(user_id):
            ok, not_subscribed = self.check_subscription(user_id)
            if not ok:
                self.send_subscription_required(chat_id, not_subscribed)
                return
        
        # Обработка состояний
        if user_id in self.user_sessions:
            session = self.user_sessions[user_id]
            if session.get('state') == 'awaiting_admin_id':
                try:
                    new_admin_id = int(message['text'].strip())
                    self.db.add_admin(new_admin_id, user_id)
                    self.send_message(chat_id, f"✅ Админ {new_admin_id} добавлен!")
                except:
                    self.send_message(chat_id, "❌ Неверный ID. Введите число.")
                del self.user_sessions[user_id]
                self.show_admin_management(chat_id)
                return
            elif session.get('state') == 'awaiting_premium_user_id':
                try:
                    target_id = int(message['text'].strip())
                    tier = session.get('tier')
                    keyboard = {
                        "inline_keyboard": [[
                            {"text": "✅ Подтвердить", "callback_data": f"admin_confirm_premium_{target_id}_{tier}"},
                            {"text": "❌ Отмена", "callback_data": "admin_give_premium"}
                        ]]
                    }
                    self.send_message(chat_id, f"Выдать тариф {tier.upper()} пользователю <code>{target_id}</code>?", keyboard)
                except:
                    self.send_message(chat_id, "❌ Неверный ID.")
                del self.user_sessions[user_id]
                return
            elif session.get('state') == 'awaiting_channel_add':
                channel = message['text'].strip()
                if not channel.startswith('@'):
                    channel = '@' + channel
                self.db.add_required_channel(channel, user_id)
                self.send_message(chat_id, f"✅ Канал {channel} добавлен в обязательные.")
                del self.user_sessions[user_id]
                self.show_channels_management(chat_id)
                return
        
        if 'text' in message:
            text = message['text']
            
            if text == '/start':
                self.cmd_start(chat_id, user_id, first_name)
            elif text == '/mybots':
                self.cmd_mybots(chat_id, user_id)
            elif text == '/profile':
                self.cmd_profile(chat_id, user_id)
            elif text == '/premium':
                self.cmd_premium(chat_id, user_id)
            elif text == '/stats' and self.db.is_admin(user_id):
                self.cmd_admin_stats(chat_id)
            elif text == '/users' and self.db.is_admin(user_id):
                self.cmd_admin_users(chat_id)
            elif text.startswith('/stop'):
                parts = text.split()
                if len(parts) > 1:
                    self.cmd_stop(chat_id, user_id, parts[1])
                else:
                    self.send_message(chat_id, "❌ Укажи ID бота: /stop <bot_id>")
            elif text.startswith('/logs'):
                parts = text.split()
                if len(parts) > 1:
                    self.cmd_logs(chat_id, user_id, parts[1])
                else:
                    self.send_message(chat_id, "❌ Укажи ID бота: /logs <bot_id>")
            elif text.startswith('/restart'):
                parts = text.split()
                if len(parts) > 1:
                    self.cmd_restart(chat_id, user_id, parts[1])
                else:
                    self.send_message(chat_id, "❌ Укажи ID бота: /restart <bot_id>")
            elif text.startswith('/delete'):
                parts = text.split()
                if len(parts) > 1:
                    self.cmd_delete(chat_id, user_id, parts[1])
                else:
                    self.send_message(chat_id, "❌ Укажи ID бота: /delete <bot_id>")
            elif text == '/help':
                self.cmd_help(chat_id)
            elif text == '/cancel' and user_id in self.user_sessions:
                del self.user_sessions[user_id]
                self.send_message(chat_id, "❌ Действие отменено.")
            else:
                if user_id in self.user_sessions and self.user_sessions[user_id].get('state') == 'waiting_token':
                    self.handle_token(chat_id, user_id, text)
        
        elif 'document' in message:
            self.handle_document(chat_id, user_id, message['document'])
        
        elif 'successful_payment' in message:
            self.handle_successful_payment(chat_id, user_id, message['successful_payment'])
    
    def handle_callback(self, callback):
        chat_id = callback['message']['chat']['id']
        user_id = callback['from']['id']
        message_id = callback['message']['message_id']
        data = callback['data']
        
        try:
            self.session.post(f"{self.api_url}/answerCallbackQuery", 
                             json={"callback_query_id": callback['id']}, timeout=3)
        except:
            pass
        
        if not self.db.is_admin(user_id) and data != "check_subscription":
            ok, not_subscribed = self.check_subscription(user_id)
            if not ok:
                self.send_subscription_required(chat_id, not_subscribed)
                return
        
        if data == "check_subscription":
            ok, not_subscribed = self.check_subscription(user_id)
            if ok:
                self.send_message(chat_id, "✅ Спасибо за подписку! Теперь вы можете пользоваться ботом.")
                self.cmd_start(chat_id, user_id, None)
            else:
                self.send_subscription_required(chat_id, not_subscribed)
        
        elif data == "upload":
            self.user_sessions[user_id] = {'state': 'waiting_file'}
            self.send_message(chat_id, 
                "📤 Отправь мне Python файл (.py) с кодом бота\n\n"
                "Файл должен содержать код, готовый к запуску.")
        
        elif data == "mybots":
            self.cmd_mybots(chat_id, user_id)
        
        elif data == "profile":
            self.cmd_profile(chat_id, user_id)
        
        elif data == "premium":
            self.cmd_premium(chat_id, user_id)
        
        elif data == "buy_premium":
            self.show_premium_plans(chat_id, user_id)
        
        elif data == "buy_pro":
            self.show_pro_plan(chat_id, user_id)
        
        elif data.startswith("confirm_premium_"):
            plan = data.replace("confirm_premium_", "")
            if plan == "premium":
                self.create_invoice(chat_id, user_id, "premium", PREMIUM_TIER['price_stars'])
            elif plan == "pro":
                self.create_invoice(chat_id, user_id, "pro", PRO_TIER['price_stars'])
        
        elif data.startswith("start_bot_"):
            bot_id = data.replace("start_bot_", "")
            success, msg = self.manager.start_bot(bot_id)
            self.send_message(chat_id, msg)
            self.cmd_mybots(chat_id, user_id)
        
        elif data.startswith("stop_bot_"):
            bot_id = data.replace("stop_bot_", "")
            success, msg = self.manager.stop_bot(bot_id)
            self.send_message(chat_id, msg)
            self.cmd_mybots(chat_id, user_id)
        
        elif data.startswith("restart_bot_"):
            bot_id = data.replace("restart_bot_", "")
            success, msg = self.manager.restart_bot(bot_id)
            self.send_message(chat_id, msg)
            self.cmd_mybots(chat_id, user_id)
        
        elif data.startswith("logs_bot_"):
            bot_id = data.replace("logs_bot_", "")
            logs = self.manager.get_bot_logs(bot_id)
            keyboard = {
                "inline_keyboard": [[
                    {"text": "◀️ Назад", "callback_data": f"view_bot_{bot_id}"}
                ]]
            }
            if logs:
                text = f"<b>📋 Логи бота {bot_id[:8]}:</b>\n<pre>{logs}</pre>"
            else:
                text = f"<b>📋 Логи бота {bot_id[:8]}:</b>\nЛогов пока нет"
            self.send_message(chat_id, text, keyboard)
        
        elif data.startswith("delete_bot_"):
            bot_id = data.replace("delete_bot_", "")
            keyboard = {
                "inline_keyboard": [[
                    {"text": "✅ Да, удалить", "callback_data": f"confirm_delete_{bot_id}"},
                    {"text": "❌ Нет", "callback_data": f"view_bot_{bot_id}"}
                ]]
            }
            self.send_message(chat_id, 
                f"⚠️ <b>Точно удалить бота {bot_id[:8]}?</b>\n"
                "Это действие нельзя отменить!", keyboard)
        
        elif data.startswith("confirm_delete_"):
            bot_id = data.replace("confirm_delete_", "")
            self.manager.stop_bot(bot_id)
            bot_dir = BASE_DIR / "bots" / bot_id
            if bot_dir.exists():
                shutil.rmtree(bot_dir)
            self.db.delete_bot(bot_id)
            self.send_message(chat_id, f"✅ Бот {bot_id[:8]} удален")
            self.cmd_mybots(chat_id, user_id)
        
        elif data.startswith("view_bot_"):
            bot_id = data.replace("view_bot_", "")
            self.show_bot_info(chat_id, user_id, bot_id)
        
        elif data == "admin_panel" and self.db.is_admin(user_id):
            self.show_admin_panel(chat_id)
        
        elif data == "admin_stats" and self.db.is_admin(user_id):
            self.cmd_admin_stats(chat_id)
        
        elif data == "admin_users" and self.db.is_admin(user_id):
            self.cmd_admin_users(chat_id)
        
        elif data == "admin_bots" and self.db.is_admin(user_id):
            self.cmd_admin_bots(chat_id)
        
        elif data == "admin_manage_admins" and self.db.is_admin(user_id):
            self.show_admin_management(chat_id)
        
        elif data == "admin_add_admin" and self.db.is_admin(user_id):
            self.user_sessions[user_id] = {'state': 'awaiting_admin_id'}
            self.send_message(chat_id, "🔹 Введите ID пользователя, которого хотите сделать админом:")
        
        elif data.startswith("admin_remove_admin_") and self.db.is_admin(user_id):
            remove_id = int(data.replace("admin_remove_admin_", ""))
            if remove_id != user_id:
                self.db.remove_admin(remove_id)
                self.send_message(chat_id, f"✅ Админ {remove_id} удалён.")
            else:
                self.send_message(chat_id, "❌ Нельзя удалить самого себя.")
            self.show_admin_management(chat_id)
        
        elif data == "admin_give_premium" and self.db.is_admin(user_id):
            self.show_give_premium_menu(chat_id)
        
        elif data.startswith("admin_give_premium_") and self.db.is_admin(user_id):
            tier = data.replace("admin_give_premium_", "")
            self.user_sessions[user_id] = {'state': 'awaiting_premium_user_id', 'tier': tier}
            self.send_message(chat_id, f"🔹 Введите ID пользователя для выдачи тарифа {tier.upper()}:")
        
        elif data.startswith("admin_confirm_premium_") and self.db.is_admin(user_id):
            parts = data.replace("admin_confirm_premium_", "").split("_")
            target_id = int(parts[0])
            tier = parts[1]
            if tier == 'premium':
                self.db.update_user_tier(target_id, 'premium', 30)
            elif tier == 'pro':
                self.db.update_user_tier(target_id, 'pro', 30)
            self.send_message(chat_id, f"✅ Тариф {tier.upper()} выдан пользователю {target_id}.")
            try:
                self.send_message(target_id, 
                    f"🎁 Администратор выдал вам тариф <b>{tier.upper()}</b> на 30 дней!\n"
                    f"Используйте /profile для просмотра.")
            except:
                pass
        
        elif data.startswith("download_bot_code_") and self.db.is_admin(user_id):
            bot_id = data.replace("download_bot_code_", "")
            bot = self.db.get_bot(bot_id)
            if bot:
                bot_dir = BASE_DIR / "bots" / bot_id
                py_files = list(bot_dir.glob("*.py"))
                if py_files:
                    file_path = py_files[0]
                    with open(file_path, 'rb') as f:
                        try:
                            self.session.post(
                                f"{self.api_url}/sendDocument",
                                data={"chat_id": chat_id},
                                files={"document": f},
                                timeout=15
                            )
                        except Exception as e:
                            self.send_message(chat_id, f"❌ Ошибка отправки: {e}")
                else:
                    self.send_message(chat_id, "❌ Файл не найден.")
            else:
                self.send_message(chat_id, "❌ Бот не найден.")
        
        elif data == "admin_channels" and self.db.is_admin(user_id):
            self.show_channels_management(chat_id)
        
        elif data == "admin_add_channel" and self.db.is_admin(user_id):
            self.user_sessions[user_id] = {'state': 'awaiting_channel_add'}
            self.send_message(chat_id, "🔹 Введите username канала (например @channel или channel):")
        
        elif data.startswith("admin_remove_channel_") and self.db.is_admin(user_id):
            channel = data.replace("admin_remove_channel_", "")
            self.db.remove_required_channel(channel)
            self.send_message(chat_id, f"✅ Канал {channel} удалён из обязательных.")
            self.show_channels_management(chat_id)
        
        elif data == "back_to_main":
            self.cmd_start(chat_id, user_id, None, edit_message_id=message_id)
    
    def handle_document(self, chat_id, user_id, document):
        if not document['file_name'].endswith('.py'):
            self.send_message(chat_id, "❌ Только .py файлы поддерживаются!")
            return
        
        if not self.db.can_create_bot(user_id):
            tier_info = self.db.get_user_tier_info(user_id)
            self.send_message(chat_id, 
                f"❌ Ты достиг лимита ботов ({tier_info['max_bots']})!\n"
                f"Купи Premium чтобы увеличить лимит: /premium")
            return
        
        file_info = self.session.get(
            f"{self.api_url}/getFile",
            params={"file_id": document['file_id']},
            timeout=10
        ).json()
        
        if not file_info['ok']:
            self.send_message(chat_id, "❌ Ошибка получения файла")
            return
        
        file_path = file_info['result']['file_path']
        file_url = f"https://api.telegram.org/file/bot{self.token}/{file_path}"
        
        self.user_sessions[user_id] = {
            "state": "waiting_token",
            "file_name": document['file_name'],
            "file_url": file_url
        }
        
        # Уведомляем админов о новом файле
        self.notify_admins_about_file(user_id, document['file_name'], file_url)
        
        self.send_message(chat_id, 
            "✅ Файл получен!\n\n"
            "📝 <b>Отправь токен бота</b> от @BotFather\n\n"
            "<i>Токен выглядит так: 1234567890:ABCdefGHIJklmNOPqrstUVwxyz</i>")
    
    def handle_token(self, chat_id, user_id, token):
        session = self.user_sessions.get(user_id)
        if not session or session.get('state') != 'waiting_token':
            return
        
        if ':' not in token or len(token) < 30:
            self.send_message(chat_id, "❌ Неверный токен! Попробуй еще раз.")
            return
        
        bot_id = str(uuid.uuid4())[:8]
        bot_dir = BASE_DIR / "bots" / bot_id
        bot_dir.mkdir(exist_ok=True)
        
        try:
            response = self.session.get(session['file_url'], timeout=10)
            if response.status_code != 200:
                self.send_message(chat_id, "❌ Ошибка скачивания файла.")
                return
            file_path = bot_dir / session['file_name']
            with open(file_path, 'wb') as f:
                f.write(response.content)
            self.db.add_bot(user_id, bot_id, session['file_name'], token)
            success, msg = self.manager.start_bot(bot_id)
            if success:
                self.send_message(chat_id, 
                    f"✅ <b>Бот создан и запущен!</b>\n\n"
                    f"ID: <code>{bot_id}</code>\n"
                    f"Имя: {session['file_name']}\n"
                    f"Статус: 🟢 Работает\n\n"
                    f"Команды:\n"
                    f"/stop {bot_id} - остановить\n"
                    f"/logs {bot_id} - логи\n"
                    f"/restart {bot_id} - перезапустить")
            else:
                self.send_message(chat_id, 
                    f"⚠️ <b>Бот создан, но не запущен</b>\n\n"
                    f"ID: <code>{bot_id}</code>\n"
                    f"Ошибка: {msg}\n\n"
                    f"Проверь код и токен, затем запусти вручную.")
            del self.user_sessions[user_id]
        except Exception as e:
            self.send_message(chat_id, f"❌ Ошибка: {str(e)[:200]}")
    
    def handle_successful_payment(self, chat_id, user_id, payment):
        payload = payment['invoice_payload']
        stars = payment['total_amount']
        
        if payload.startswith('premium_'):
            self.db.update_user_tier(user_id, 'premium', 30)
            self.send_message(chat_id, 
                f"✅ <b>Спасибо за покупку Premium!</b>\n\n"
                f"⭐ Потрачено звезд: {stars}\n"
                f"📅 Подписка активна 30 дней\n"
                f"🤖 Теперь ты можешь создать до 5 ботов!")
        elif payload.startswith('pro_'):
            self.db.update_user_tier(user_id, 'pro', 30)
            self.send_message(chat_id, 
                f"✅ <b>Спасибо за покупку PRO!</b>\n\n"
                f"⭐ Потрачено звезд: {stars}\n"
                f"📅 Подписка активна 30 дней\n"
                f"🤖 Теперь ты можешь создать до 15 ботов!")
    
    def create_invoice(self, chat_id, user_id, tier, stars):
        if tier == 'premium':
            title = "Premium подписка (30 дней)"
            description = (
                f"✅ 5 ботов вместо 1\n"
                f"✅ Приоритетная поддержка\n"
                f"✅ Автоматический перезапуск\n"
                f"✅ Без рекламы"
            )
            payload = f"premium_{user_id}_{int(time.time())}"
        else:
            title = "PRO подписка (30 дней)"
            description = (
                f"✅ 15 ботов вместо 1\n"
                f"✅ Premium функции\n"
                f"✅ Выделенные ресурсы\n"
                f"✅ Ранний доступ к новым функциям"
            )
            payload = f"pro_{user_id}_{int(time.time())}"
        self.send_invoice(chat_id, title, description, payload, stars)
    
    def handle_pre_checkout_query(self, query):
        query_id = query['id']
        payload = query['invoice_payload']
        if payload.startswith('premium_') or payload.startswith('pro_'):
            self.answer_pre_checkout_query(query_id, ok=True)
        else:
            self.answer_pre_checkout_query(query_id, ok=False, error_message="Неверный платеж")
    
    # ============= КОМАНДЫ ПОЛЬЗОВАТЕЛЯ =============
    def cmd_start(self, chat_id, user_id, first_name, edit_message_id=None):
        user = self.db.get_user(user_id)
        tier_info = self.db.get_user_tier_info(user_id)
        active = self.db.check_subscription(user_id)
        
        if user and user['tier'] != 'free' and active:
            days_left = (user['subscription_end'] - datetime.now()).days
            tier_text = f"<b>{user['tier'].upper()}</b> (осталось {days_left} дн.)"
        else:
            tier_text = "<b>FREE</b>"
        
        user_bots = self.db.get_user_bots(user_id)
        running_bots = len([b for b in user_bots if b['status'] == 'running'])
        
        text = (
            f"👋 <b>Добро пожаловать в Bot Hosting!</b>\n\n"
            f"📊 <b>Твой статус:</b>\n"
            f"• Тариф: {tier_text}\n"
            f"• Ботов: {len(user_bots)}/{tier_info['max_bots']}\n"
            f"• Запущено: {running_bots}\n\n"
            f"<b>Что умеет бот:</b>\n"
            f"• Хостинг Python ботов 24/7\n"
            f"• Мониторинг и авто-перезапуск\n"
            f"• Логи и статистика\n"
            f"• Оплата звездами Telegram\n\n"
            f"<i>Выбери действие:</i>"
        )
        
        keyboard = {
            "inline_keyboard": [
                [{"text": "📤 Загрузить бота", "callback_data": "upload"}],
                [{"text": "🤖 Мои боты", "callback_data": "mybots"}],
                [{"text": "👤 Профиль", "callback_data": "profile"}],
                [{"text": "⭐ Premium", "callback_data": "premium"}]
            ]
        }
        
        if self.db.is_admin(user_id):
            keyboard["inline_keyboard"].append([{"text": "👑 Админ панель", "callback_data": "admin_panel"}])
        
        if edit_message_id:
            try:
                self.session.post(f"{self.api_url}/editMessageText", json={
                    "chat_id": chat_id,
                    "message_id": edit_message_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "reply_markup": keyboard
                }, timeout=5)
            except:
                pass
        else:
            self.send_message(chat_id, text, keyboard)
    
    def cmd_profile(self, chat_id, user_id):
        user = self.db.get_user(user_id)
        if not user:
            return
        tier_info = self.db.get_user_tier_info(user_id)
        active = self.db.check_subscription(user_id)
        bots = self.db.get_user_bots(user_id)
        running_bots = len([b for b in bots if b['status'] == 'running'])
        
        text = (
            f"👤 <b>Твой профиль</b>\n\n"
            f"ID: <code>{user_id}</code>\n"
            f"Username: @{user['username']}\n"
            f"Зарегистрирован: {user['joined_at'].strftime('%Y-%m-%d') if user['joined_at'] else 'Неизвестно'}\n\n"
            f"📊 <b>Статистика:</b>\n"
            f"• Тариф: <b>{user['tier'].upper()}</b>\n"
        )
        
        if user['tier'] != 'free' and active and user['subscription_end']:
            days_left = (user['subscription_end'] - datetime.now()).days
            text += f"• Подписка активна: {days_left} дн.\n"
        
        text += (
            f"• Всего ботов: {user['total_bots']}\n"
            f"• Сейчас активно: {running_bots}\n"
            f"• Максимум ботов: {tier_info['max_bots']}\n"
            f"• Потрачено звезд: {user['total_spent']}\n\n"
        )
        
        keyboard = {
            "inline_keyboard": [
                [{"text": "⭐ Купить Premium", "callback_data": "premium"}],
                [{"text": "◀️ Назад", "callback_data": "back_to_main"}]
            ]
        }
        
        self.send_message(chat_id, text, keyboard)
    
    def cmd_mybots(self, chat_id, user_id):
        bots = self.db.get_user_bots(user_id)
        
        if not bots:
            keyboard = {
                "inline_keyboard": [
                    [{"text": "📤 Загрузить бота", "callback_data": "upload"}],
                    [{"text": "◀️ Назад", "callback_data": "back_to_main"}]
                ]
            }
            self.send_message(chat_id, 
                "🤖 <b>У тебя пока нет ботов</b>\n\n"
                "Нажми 'Загрузить бота' чтобы создать первого!", keyboard)
            return
        
        text = "<b>🤖 Твои боты:</b>\n\n"
        keyboard = {"inline_keyboard": []}
        
        for bot in bots:
            status_emoji = "🟢" if bot['status'] == 'running' else '🔴'
            created = bot['created_at'].strftime('%Y-%m-%d') if bot['created_at'] else 'Неизвестно'
            
            text += f"{status_emoji} <b>{bot['name'][:30]}</b>\n"
            text += f"   ID: <code>{bot['bot_id']}</code>\n"
            text += f"   Статус: {bot['status']}\n"
            text += f"   Создан: {created}\n\n"
            
            keyboard["inline_keyboard"].append([{
                "text": f"📋 {bot['name'][:20]}",
                "callback_data": f"view_bot_{bot['bot_id']}"
            }])
        
        keyboard["inline_keyboard"].append([{"text": "📤 Загрузить бота", "callback_data": "upload"}])
        keyboard["inline_keyboard"].append([{"text": "◀️ Назад", "callback_data": "back_to_main"}])
        
        self.send_message(chat_id, text, keyboard)
    
    def show_bot_info(self, chat_id, user_id, bot_id):
        bot = self.db.get_bot(bot_id)
        if not bot or bot['user_id'] != user_id:
            self.send_message(chat_id, "❌ Бот не найден")
            return
        
        status_emoji = "🟢" if bot['status'] == 'running' else '🔴'
        
        text = (
            f"🤖 <b>{bot['name']}</b>\n\n"
            f"ID: <code>{bot['bot_id']}</code>\n"
            f"Статус: {status_emoji} {bot['status']}\n"
            f"Создан: {bot['created_at'].strftime('%Y-%m-%d %H:%M') if bot['created_at'] else 'Неизвестно'}\n"
        )
        
        if bot['last_started']:
            text += f"Последний запуск: {bot['last_started'].strftime('%Y-%m-%d %H:%M')}\n"
        
        text += f"\n<b>Управление:</b>"
        
        keyboard = {"inline_keyboard": []}
        
        control_row = []
        if bot['status'] == 'running':
            control_row.append({"text": "🛑 Стоп", "callback_data": f"stop_bot_{bot_id}"})
            control_row.append({"text": "🔄 Рестарт", "callback_data": f"restart_bot_{bot_id}"})
        else:
            control_row.append({"text": "▶️ Старт", "callback_data": f"start_bot_{bot_id}"})
        
        keyboard["inline_keyboard"].append(control_row)
        keyboard["inline_keyboard"].append([
            {"text": "📋 Логи", "callback_data": f"logs_bot_{bot_id}"},
            {"text": "🗑 Удалить", "callback_data": f"delete_bot_{bot_id}"}
        ])
        keyboard["inline_keyboard"].append([{"text": "◀️ Назад", "callback_data": "mybots"}])
        
        self.send_message(chat_id, text, keyboard)
    
    def cmd_premium(self, chat_id, user_id):
        user = self.db.get_user(user_id)
        active = self.db.check_subscription(user_id)
        
        text = (
            "⭐ <b>Premium тарифы</b>\n\n"
            "🚀 <b>FREE</b> - Бесплатно\n"
            "• 1 бот\n"
            "• Базовый мониторинг\n"
            "• Логи на 24 часа\n\n"
        )
        
        if user and user['tier'] != 'free' and active and user['subscription_end']:
            days_left = (user['subscription_end'] - datetime.now()).days
            text += f"✨ <b>У тебя активен {user['tier'].upper()}!</b> (осталось {days_left} дн.)\n\n"
        
        text += (
            "💎 <b>PREMIUM</b> - 100 ⭐/30 дней\n"
            "• 5 ботов\n"
            "• Приоритетная поддержка\n"
            "• Автоматический перезапуск\n"
            "• Логи на 7 дней\n\n"
            "👑 <b>PRO</b> - 250 ⭐/30 дней\n"
            "• 15 ботов\n"
            "• Premium функции\n"
            "• Выделенные ресурсы\n"
            "• Ранний доступ к новым функциям\n\n"
            "<i>Оплата звездами Telegram</i>"
        )
        
        keyboard = {
            "inline_keyboard": [
                [{"text": "💎 Купить Premium (100 ⭐)", "callback_data": "buy_premium"}],
                [{"text": "👑 Купить PRO (250 ⭐)", "callback_data": "buy_pro"}],
                [{"text": "◀️ Назад", "callback_data": "back_to_main"}]
            ]
        }
        
        self.send_message(chat_id, text, keyboard)
    
    def show_premium_plans(self, chat_id, user_id):
        text = (
            "💎 <b>Premium подписка</b>\n\n"
            "✅ 5 ботов вместо 1\n"
            "✅ Приоритетная поддержка\n"
            "✅ Автоматический перезапуск\n"
            "✅ Логи на 7 дней\n"
            "✅ Без рекламы\n\n"
            f"💰 <b>Цена: {PREMIUM_TIER['price_stars']} ⭐</b> (30 дней)\n\n"
            "<i>Подтверди покупку:</i>"
        )
        
        keyboard = {
            "inline_keyboard": [
                [{"text": "✅ Подтвердить", "callback_data": "confirm_premium_premium"}],
                [{"text": "◀️ Назад", "callback_data": "premium"}]
            ]
        }
        
        self.send_message(chat_id, text, keyboard)
    
    def show_pro_plan(self, chat_id, user_id):
        text = (
            "👑 <b>PRO подписка</b>\n\n"
            "✅ 15 ботов вместо 1\n"
            "✅ Premium функции\n"
            "✅ Выделенные ресурсы\n"
            "✅ Ранний доступ к новым функциям\n"
            "✅ Приоритетная поддержка\n\n"
            f"💰 <b>Цена: {PRO_TIER['price_stars']} ⭐</b> (30 дней)\n\n"
            "<i>Подтверди покупку:</i>"
        )
        
        keyboard = {
            "inline_keyboard": [
                [{"text": "✅ Подтвердить", "callback_data": "confirm_premium_pro"}],
                [{"text": "◀️ Назад", "callback_data": "premium"}]
            ]
        }
        
        self.send_message(chat_id, text, keyboard)
    
    def cmd_stop(self, chat_id, user_id, bot_id):
        bot = self.db.get_bot(bot_id)
        if not bot or bot['user_id'] != user_id:
            self.send_message(chat_id, "❌ Бот не найден")
            return
        success, msg = self.manager.stop_bot(bot_id)
        self.send_message(chat_id, msg)
    
    def cmd_logs(self, chat_id, user_id, bot_id):
        bot = self.db.get_bot(bot_id)
        if not bot or bot['user_id'] != user_id:
            self.send_message(chat_id, "❌ Бот не найден")
            return
        logs = self.manager.get_bot_logs(bot_id)
        if logs:
            text = f"<b>📋 Логи {bot_id[:8]}:</b>\n<pre>{logs}</pre>"
        else:
            text = f"<b>📋 Логи {bot_id[:8]}:</b>\nЛогов пока нет"
        self.send_message(chat_id, text)
    
    def cmd_restart(self, chat_id, user_id, bot_id):
        bot = self.db.get_bot(bot_id)
        if not bot or bot['user_id'] != user_id:
            self.send_message(chat_id, "❌ Бот не найден")
            return
        success, msg = self.manager.restart_bot(bot_id)
        self.send_message(chat_id, msg)
    
    def cmd_delete(self, chat_id, user_id, bot_id):
        bot = self.db.get_bot(bot_id)
        if not bot or bot['user_id'] != user_id:
            self.send_message(chat_id, "❌ Бот не найден")
            return
        keyboard = {
            "inline_keyboard": [[
                {"text": "✅ Да, удалить", "callback_data": f"confirm_delete_{bot_id}"},
                {"text": "❌ Нет", "callback_data": f"view_bot_{bot_id}"}
            ]]
        }
        self.send_message(chat_id, 
            f"⚠️ <b>Точно удалить бота {bot_id[:8]}?</b>\n"
            "Это действие нельзя отменить!", keyboard)
    
    def cmd_help(self, chat_id):
        text = (
            "📚 <b>Справка по командам</b>\n\n"
            "<b>Основные:</b>\n"
            "/start - Главное меню\n"
            "/mybots - Мои боты\n"
            "/profile - Профиль\n"
            "/premium - Premium тарифы\n\n"
            "<b>Управление ботами:</b>\n"
            "/stop &lt;id&gt; - Остановить бота\n"
            "/logs &lt;id&gt; - Логи бота\n"
            "/restart &lt;id&gt; - Перезапустить\n"
            "/delete &lt;id&gt; - Удалить бота\n\n"
            "<b>Другое:</b>\n"
            "/help - Это сообщение\n"
            "/cancel - Отменить текущее действие\n\n"
            "<i>Как загрузить бота:</i>\n"
            "1. /start\n"
            "2. 'Загрузить бота'\n"
            "3. Отправить .py файл\n"
            "4. Отправить токен"
        )
        self.send_message(chat_id, text)
    
    # ============= АДМИН КОМАНДЫ =============
    def show_admin_panel(self, chat_id):
        stats = self.db.get_stats_summary()
        
        text = (
            "👑 <b>Админ панель</b>\n\n"
            f"📊 <b>Статистика:</b>\n"
            f"• Всего пользователей: {stats['total_users']}\n"
            f"• Всего ботов: {stats['total_bots']}\n"
            f"• Сейчас запущено: {stats['running_bots']}\n"
            f"• Всего звезд заработано: {stats['total_stars']} ⭐\n\n"
            f"📈 <b>Сегодня:</b>\n"
        )
        
        if stats['today']:
            text += (
                f"• Новых пользователей: {stats['today']['total_users'] - stats['total_users']}\n"
                f"• Новых ботов: {stats['today']['total_bots'] - stats['total_bots']}\n"
                f"• Транзакций: {stats['today']['total_transactions']}\n"
            )
        
        keyboard = {
            "inline_keyboard": [
                [{"text": "📊 Статистика", "callback_data": "admin_stats"}],
                [{"text": "👥 Пользователи", "callback_data": "admin_users"}],
                [{"text": "🤖 Все боты", "callback_data": "admin_bots"}],
                [{"text": "👥 Управление админами", "callback_data": "admin_manage_admins"}],
                [{"text": "🎁 Выдать Premium/PRO", "callback_data": "admin_give_premium"}],
                [{"text": "📢 Обязательные каналы", "callback_data": "admin_channels"}],
                [{"text": "◀️ Назад", "callback_data": "back_to_main"}]
            ]
        }
        
        self.send_message(chat_id, text, keyboard)
    
    def cmd_admin_stats(self, chat_id):
        self.db.update_stats()
        stats = self.db.get_stats_summary()
        
        text = (
            "📊 <b>Детальная статистика</b>\n\n"
            f"👥 <b>Пользователи:</b>\n"
            f"• Всего: {stats['total_users']}\n"
            f"• С премиумом: [расчет...]\n"
            f"• Активных сегодня: [расчет...]\n\n"
            f"🤖 <b>Боты:</b>\n"
            f"• Всего создано: {stats['total_bots']}\n"
            f"• Сейчас запущено: {stats['running_bots']}\n"
            f"• Среднее на пользователя: {stats['total_bots']/max(stats['total_users'],1):.1f}\n\n"
            f"💰 <b>Финансы:</b>\n"
            f"• Всего звезд: {stats['total_stars']} ⭐\n"
            f"• В рублях (прим.): ~{stats['total_stars'] * 2} ₽\n\n"
            f"🔄 <b>Система:</b>\n"
            f"• Запущено процессов: {len(self.manager.get_all_running_bots())}\n"
            f"• Директория: {BASE_DIR}"
        )
        
        keyboard = {
            "inline_keyboard": [
                [{"text": "◀️ Назад", "callback_data": "admin_panel"}]
            ]
        }
        
        self.send_message(chat_id, text, keyboard)
    
    def cmd_admin_users(self, chat_id):
        users = self.db.get_all_users(20)
        
        text = "<b>👥 Последние пользователи:</b>\n\n"
        
        for user in users:
            active = self.db.check_subscription(user['user_id'])
            status = "🟢" if active else "🔴"
            tier = user['tier'].upper()
            
            text += (
                f"{status} <b>{user['username']}</b>\n"
                f"   ID: <code>{user['user_id']}</code>\n"
                f"   Тариф: {tier}, Ботов: {user['total_bots']}\n"
                f"   Зарегистрирован: {user['joined_at'].strftime('%Y-%m-%d') if user['joined_at'] else 'Неизвестно'}\n\n"
            )
        
        keyboard = {
            "inline_keyboard": [
                [{"text": "◀️ Назад", "callback_data": "admin_panel"}]
            ]
        }
        
        self.send_message(chat_id, text, keyboard)
    
    def cmd_admin_bots(self, chat_id):
        bots = self.db.get_all_bots(20)
        
        if not bots:
            self.send_message(chat_id, "🤖 Ботов пока нет.")
            return
        
        text = "<b>🤖 Последние боты:</b>\n\n"
        keyboard = {"inline_keyboard": []}
        
        for bot in bots:
            status_emoji = "🟢" if bot['status'] == 'running' else '🔴'
            created = bot['created_at'].strftime('%Y-%m-%d') if bot['created_at'] else 'Неизвестно'
            text += f"{status_emoji} <b>{bot['name'][:30]}</b>\n"
            text += f"   Владелец: @{bot['username']}\n"
            text += f"   ID: <code>{bot['bot_id']}</code>\n"
            text += f"   Статус: {bot['status']}\n"
            text += f"   Создан: {created}\n\n"
            keyboard["inline_keyboard"].append([{
                "text": f"📥 {bot['name'][:15]}",
                "callback_data": f"download_bot_code_{bot['bot_id']}"
            }])
        
        keyboard["inline_keyboard"].append([{"text": "◀️ Назад", "callback_data": "admin_panel"}])
        self.send_message(chat_id, text, keyboard)
    
    def show_admin_management(self, chat_id):
        admins = self.db.get_admins()
        text = "👥 <b>Администраторы (из БД):</b>\n\n"
        if admins:
            for admin_id in admins:
                text += f"• <code>{admin_id}</code>\n"
        else:
            text += "Нет администраторов в БД.\n"
        text += f"\n📌 Статический список: {ADMIN_IDS}"
        
        keyboard = {
            "inline_keyboard": [
                [{"text": "➕ Добавить админа", "callback_data": "admin_add_admin"}]
            ]
        }
        for admin_id in admins:
            if admin_id not in ADMIN_IDS:
                keyboard["inline_keyboard"].append([{
                    "text": f"❌ Удалить {admin_id}",
                    "callback_data": f"admin_remove_admin_{admin_id}"
                }])
        keyboard["inline_keyboard"].append([{"text": "◀️ Назад", "callback_data": "admin_panel"}])
        self.send_message(chat_id, text, keyboard)
    
    def show_give_premium_menu(self, chat_id):
        keyboard = {
            "inline_keyboard": [
                [{"text": "💎 Premium (30 дней)", "callback_data": "admin_give_premium_premium"}],
                [{"text": "👑 PRO (30 дней)", "callback_data": "admin_give_premium_pro"}],
                [{"text": "◀️ Назад", "callback_data": "admin_panel"}]
            ]
        }
        self.send_message(chat_id, "🎁 Выберите тариф для выдачи:", keyboard)
    
    def show_channels_management(self, chat_id):
        channels = self.db.get_required_channels()
        text = "📢 <b>Обязательные каналы для подписки</b>\n\n"
        if channels:
            for ch in channels:
                text += f"• {ch}\n"
        else:
            text += "Список пуст.\n"
        
        keyboard = {
            "inline_keyboard": [
                [{"text": "➕ Добавить канал", "callback_data": "admin_add_channel"}]
            ]
        }
        for ch in channels:
            keyboard["inline_keyboard"].append([{
                "text": f"❌ Удалить {ch}",
                "callback_data": f"admin_remove_channel_{ch}"
            }])
        keyboard["inline_keyboard"].append([{"text": "◀️ Назад", "callback_data": "admin_panel"}])
        self.send_message(chat_id, text, keyboard)
    
    # ============= ЗАПУСК =============
    def run(self):
        print("🤖 Ожидание команд...")
        
        while True:
            try:
                response = self.session.get(
                    f"{self.api_url}/getUpdates",
                    params={
                        "offset": self.last_update_id + 1,
                        "timeout": 30
                    },
                    timeout=35
                ).json()
                
                if response['ok'] and response['result']:
                    for update in response['result']:
                        self.last_update_id = update['update_id']
                        
                        if 'message' in update:
                            self.handle_message(update['message'])
                        elif 'callback_query' in update:
                            self.handle_callback(update['callback_query'])
                        elif 'pre_checkout_query' in update:
                            self.handle_pre_checkout_query(update['pre_checkout_query'])
                else:
                    time.sleep(1)  # небольшая пауза, если нет обновлений
                
                # Обновляем статистику раз в час
                if int(time.time()) % 3600 == 0:
                    self.db.update_stats()
                
            except KeyboardInterrupt:
                print("\n👋 Бот остановлен")
                break
            except Exception as e:
                print(f"Ошибка: {e}")
                time.sleep(5)

# ============= ЗАПУСК =============
if __name__ == "__main__":
    print("=" * 60)
    print("🚀 Bot Hosting Premium с оплатой звездами")
    print("=" * 60)
    
    if BOT_TOKEN == "YOUR_BOT_TOKEN":
        print("❌ ЗАМЕНИ ТОКЕН НА СВОЙ!")
        print("Получи токен у @BotFather")
        sys.exit(1)
    
    bot = HostingBot(BOT_TOKEN)
    
    try:
        bot.run()
    except KeyboardInterrupt:
        print("\n👋 Бот остановлен")