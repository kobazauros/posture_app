import html
import telebot
from telebot import types
import os
from dotenv import load_dotenv
import logging
from security import encode_token, register_token
import time

# --- КОНФИГУРАЦИЯ ---
load_dotenv()
# Токен вашего бота от @BotFather
TOKEN = os.getenv("TOKEN")
if not TOKEN:
    raise ValueError("ОШИБКА: TELEGRAM_BOT_TOKEN не найден в файле .env!")

# API_KEY = os.getenv("GOOGLE_AI_API_KEY_POSTUREAI")
# client = genai.Client(api_key=API_KEY) if API_KEY else None


# Базовый URL вашего сайта (через ngrok или постоянный домен)
# Важно: должен быть HTTPS для работы камеры и датчиков в браузере
WEB_URL = "https://speak-better.space/posture/"

# Настройка логирования для отслеживания действий бота
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Функция-фильтр против спама таймаутов
def filter_timeout_spam(record):
    message = record.getMessage()
    # Если в логе есть упоминание таймаута — возвращаем False (скрываем лог)
    return "Read timed out" not in message and "ReadTimeout" not in message

# Применяем эту функцию как фильтр к логгеру TeleBot
logging.getLogger('TeleBot').addFilter(filter_timeout_spam)

bot = telebot.TeleBot(TOKEN, threaded=True)

def reset_mini_app_interface():
    """
    Принудительно сбрасывает кнопку меню до стандартной (команды).
    Это критически важно, чтобы Telegram перестал считать бота приложением (Mini App).
    """
    try:
        # Устанавливаем стандартную кнопку 'Menu' вместо 'Web App'
        bot.set_chat_menu_button(menu_button=types.MenuButtonDefault())
        logger.info("Интерфейс Mini App успешно отключен. Кнопка меню сброшена.")
    except Exception as e:
        logger.error(f"Ошибка при сбросе кнопки меню: {e}")

def setup_bot_commands():
    """Устанавливает меню команд бота"""
    commands = [
        types.BotCommand("start", "Начать анализ (получить новую ссылку)"),
        types.BotCommand("help", "Справка по системе"),
        types.BotCommand("id", "Ваш Telegram ID")
    ]
    try:
        bot.set_my_commands(commands)
        logger.info("Меню команд успешно обновлено.")
    except Exception as e:
        logger.error(f"Ошибка при установке команд: {e}")

@bot.message_handler(commands=['start'])
def send_welcome(message):
    """
    Обработчик команды /start. 
    Отправляет пользователю персональную ссылку для открытия в СИСТЕМНОМ браузере.
    """
    user_id = message.from_user.id
    first_name = html.escape(message.from_user.first_name or '')

    # Генерируем зашифрованный токен (живет до закрытия сессии)
    secure_token = encode_token(user_id)
    register_token(user_id, secure_token)
    
    # Формируем ссылку с ID пользователя для идентификации на сервере
    clean_url = WEB_URL.rstrip('/')
    # Добавляем параметр версии, чтобы Telegram-браузер сбросил кэш главной страницы (index.html)
    # иначе он будет всегда грузить старый index.html с v=11
    personal_link = f"{clean_url}/?v=13#t={secure_token}"
    
    # Создаем клавиатуру с кнопкой-ссылкой (url= заставляет открыть внешний браузер)
    markup = types.InlineKeyboardMarkup()
    btn = types.InlineKeyboardButton(
        text="🚀 Начать анализ осанки", 
        url=personal_link
    )
    markup.add(btn)

    welcome_text = (
        f"Здравствуйте, <b>{first_name}</b>! 👋\n\n"
        "Для проведения точного анализа осанки недостаточно встроенной камеры Telegram. "
        "Необходимо испольовать AR-трафарет, для чего необходимо перейти на внешний сайт.\n"
        "<b>Инструкция:</b>\n"
        "1️⃣ Нажмите кнопку ниже.\n"
        "2️⃣ В браузере разрешите доступ к камере.\n"
        "3️⃣ Сделайте 3 снимка, следуя подсказкам уровня.\n\n"
        "<i>Отчет будет отправлен вам в этот чат после проверки врачом.</i>"
    )
    
    bot.send_message(
        message.chat.id, 
        welcome_text, 
        reply_markup=markup, 
        parse_mode="HTML"
    )

@bot.message_handler(commands=['id'])
def show_id(message):
    """Команда для получения ID чата пользователем"""
    bot.reply_to(message, f"Ваш Telegram ID: <code>{message.from_user.id}</code>", parse_mode="HTML")

from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, WebAppInfo
from database import get_user_by_telegram_id

@bot.message_handler(commands=['help'])
def show_help(message):
    """Справочная информация (Открывает мануал)"""
    # Формируем простую ссылку на инструкцию
    import time
    clean_url = WEB_URL.rstrip('/')
    manual_url = f"{clean_url}/manual/index.html?v={int(time.time())}"
    
    markup = InlineKeyboardMarkup()
    btn = InlineKeyboardButton(
        text="📖 Открыть руководство",
        web_app=WebAppInfo(url=manual_url)
    )
    markup.add(btn)
    
    help_text = (
        "<b>Руководство пользователя</b>\n\n"
        "Нажмите на кнопку ниже, чтобы открыть подробную инструкцию по работе с системой прямо в Telegram."
    )
    bot.send_message(message.chat.id, help_text, reply_markup=markup, parse_mode="HTML")

from database import update_user_role, get_user_by_telegram_id

@bot.callback_query_handler(func=lambda call: call.data.startswith('approve_spec_') or call.data.startswith('reject_spec_'))
def handle_specialist_approval(call):
    # Only a user with role 'admin' may approve or reject specialists. The button
    # alone is not proof: it can be pressed by anyone who sees the message.
    from database import get_admins
    admin_ids = {str(a.get('telegram_id')) for a in get_admins()}
    if str(call.from_user.id) not in admin_ids:
        bot.answer_callback_query(call.id, "Недостаточно прав.", show_alert=True)
        return

    action, user_id_str = call.data.rsplit('_', 1)
    try:
        user_id = int(user_id_str)
    except ValueError:
        bot.answer_callback_query(call.id, "Некорректный запрос.")
        return

    # Get user to fetch first name
    user = get_user_by_telegram_id(user_id)
    first_name = html.escape(user.get('first_name') or '') if user else 'Специалист'
    last_name = html.escape(user.get('last_name') or '') if user else ''
    full_name = f"{first_name} {last_name}".strip()

    if action == 'approve_spec':
        update_user_role(user_id, 'specialist-approved')
        try:
            bot.send_message(user_id, f"Здравствуйте {first_name}, Ваша заявка одобрена, запустите анализ осанки повторно.")
        except Exception as e:
            logger.error(f"Failed to send approval message to {user_id}: {e}")
            
        bot.edit_message_text(f"✅ Заявка специалиста <b>{full_name}</b> одобрена.", 
                              call.message.chat.id, 
                              call.message.message_id,
                              parse_mode="HTML")
                              
    elif action == 'reject_spec':
        update_user_role(user_id, 'specialist-refused')
        try:
            bot.send_message(user_id, f"Здравствуйте {first_name}, Ваша заявка отклонена, свяжитесь с администратором.")
        except Exception as e:
            logger.error(f"Failed to send rejection message to {user_id}: {e}")
            
        bot.edit_message_text(f"❌ Заявка специалиста <b>{full_name}</b> отклонена.", 
                              call.message.chat.id, 
                              call.message.message_id,
                              parse_mode="HTML")

if __name__ == "__main__":
    # Выполняем сброс настроек Mini App при каждом запуске
    reset_mini_app_interface()
    setup_bot_commands()
    
    print("------------------------------------------")
    print(f"🚀 Бот запущен в режиме ЧИСТОГО ВЕБ-КУРЬЕРА")
    print(f"📡 Ссылка на сайт: {WEB_URL}")
    print("------------------------------------------")
    
    # Запуск бота
    while True:
            try:
                bot.infinity_polling(
                    timeout=60, 
                    long_polling_timeout=60, 
                    skip_pending=True
                )
            except Exception as e:
                logger.error(f"Бот упал с ошибкой: {e}. Перезапуск через 10 секунд...")
                time.sleep(10) # Пауза перед рестартом
