#!/usr/bin/env python3
"""
Advanced Telegram Quiz Bot
Supports: normal groups, supergroups, forum/topic groups
"""

import asyncio
import logging
import sys
from aiogram import Bot, Dispatcher
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.storage.memory import MemoryStorage

from config.settings import settings
from database.db import Database
from handlers import admin, quiz, user, questions
from utils.logger import setup_logger

logger = setup_logger(__name__)


async def main():
    logger.info("Starting Quiz Bot...")

    # Initialize database
    db = Database(settings.DATABASE_URL)
    await db.initialize()
    logger.info("Database initialized.")

    # Initialize bot & dispatcher
    bot = Bot(
        token=settings.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    storage = MemoryStorage()
    dp = Dispatcher(storage=storage)

    # Inject db into bot data
    dp["db"] = db

    # Register routers
    dp.include_router(admin.router)
    dp.include_router(questions.router)
    dp.include_router(quiz.router)
    dp.include_router(user.router)

    # Delete webhook and start polling
    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("Bot is polling...")

    try:
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        await db.close()
        await bot.session.close()
        logger.info("Bot stopped.")


if __name__ == "__main__":
    asyncio.run(main())
