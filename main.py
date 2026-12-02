import logging
import os

from dotenv import load_dotenv
from telegram.ext import Application, MessageHandler, filters

from db import Database
from handlers.archive import DB_KEY, register_archive_handlers
from handlers.autoreply import register_autoreply_handlers
from handlers.chat_commands import register_chat_command_handlers
from handlers.commands import register_bot_chat_handlers
from handlers.groups import register_group_handlers
from handlers.voice import business_voice_handler
from services.transcriber import warmup

load_dotenv()

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# httpx на INFO пишет каждый запрос с полным URL, а в нём токен бота — глушим до WARNING
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

ALLOWED_UPDATES = [
    "message",
    "edited_message",        # правки в группах
    "my_chat_member",        # бота добавили в группу или убрали
    "business_connection",
    "business_message",
    "edited_business_message",
    "deleted_business_messages",
]


async def post_init(app: Application) -> None:
    """Подключает архив и прогревает распознавание. Без DATABASE_URL — только голосовые."""
    dsn = os.environ.get("DATABASE_URL", "").strip()
    if not dsn:
        logger.warning("DATABASE_URL не задан — архив выключен, работают только голосовые")
    else:
        database = Database(dsn)
        app.bot_data[DB_KEY] = database
        await database.connect()  # недоступная база не мешает старту: ошибка в логе, повтор позже
    await warmup(app)  # загрузка GigaAM; ошибка прогрева бота не останавливает


async def post_shutdown(app: Application) -> None:
    database = app.bot_data.pop(DB_KEY, None)
    if database is not None:
        await database.close()


def build_application(token: str) -> Application:
    app = (
        Application.builder()
        .token(token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    # Архив — отдельная группа, срабатывает до остальных обработчиков
    register_archive_handlers(app)
    register_group_handlers(app)

    # Группа 0: команды владельца в переписке (останавливают дальнейшую обработку),
    # команды в чате бота и голосовые. Фильтры не пересекаются.
    register_chat_command_handlers(app)
    register_bot_chat_handlers(app)

    # Голосовые в бизнес-сообщениях
    app.add_handler(
        MessageHandler(filters.VOICE & filters.UpdateType.BUSINESS_MESSAGE, business_voice_handler)
    )

    # Группа 1: автоответы на входящие. Команда владельца сюда не доходит.
    register_autoreply_handlers(app)
    return app


def main() -> None:
    app = build_application(os.environ["TELEGRAM_BOT_TOKEN"])
    logger.info("Bot started")
    app.run_polling(allowed_updates=ALLOWED_UPDATES)


if __name__ == "__main__":
    main()
