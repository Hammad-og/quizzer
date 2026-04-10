#!/usr/bin/env python3
"""
Advanced Telegram Quiz Bot - Single File Version
No external module imports needed - everything in one file
"""

import asyncio
import json
import logging
import os
import random
import sys
import time
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Tuple

import aiosqlite
from aiogram import Bot, Dispatcher, Router, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery,
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
)

# ─── Logging ──────────────────────────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    stream=sys.stdout
)
logging.getLogger("aiogram").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

# ─── Settings ─────────────────────────────────────────────────────────────────

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DATABASE_URL = os.getenv("DATABASE_URL", "quiz_bot.db")
QUESTION_TIMER = int(os.getenv("QUESTION_TIMER", "20"))
BETWEEN_DELAY = float(os.getenv("BETWEEN_DELAY", "3"))
TOP_LEADERBOARD = 15
ANSWER_COOLDOWN = 0.5
SUPER_ADMINS = [
    int(x) for x in os.getenv("SUPER_ADMINS", "").split(",")
    if x.strip().isdigit()
]

# Clean up db path
DB_PATH = DATABASE_URL.replace("sqlite+aiosqlite:///", "").replace("sqlite:///", "")

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN environment variable is not set!")

# ─── Anti-spam ────────────────────────────────────────────────────────────────

_last_press: Dict[int, float] = {}

def is_spam(user_id: int) -> bool:
    now = time.monotonic()
    last = _last_press.get(user_id, 0)
    if now - last < ANSWER_COOLDOWN:
        return True
    _last_press[user_id] = now
    return False

# ─── Helpers ──────────────────────────────────────────────────────────────────

def get_thread_id(message: Message) -> Optional[int]:
    if message.is_topic_message:
        return message.message_thread_id
    return None

def get_thread_id_cb(callback: CallbackQuery) -> Optional[int]:
    if callback.message and callback.message.is_topic_message:
        return callback.message.message_thread_id
    return None

def accuracy_pct(correct: int, total: int) -> float:
    if total == 0:
        return 0.0
    return round(correct * 100 / total, 1)

RANK_EMOJIS = {1: "🥇", 2: "🥈", 3: "🥉"}

def rank_emoji(rank: int) -> str:
    return RANK_EMOJIS.get(rank, f"{rank}.")

def build_question_text(q: dict, index: int, total: int) -> str:
    opts = "\n".join(
        f"  <b>{chr(65+i)}.</b> {opt}"
        for i, opt in enumerate(q["options"])
    )
    return (
        f"❓ <b>Question {index}/{total}</b>\n\n"
        f"{q['question']}\n\n"
        f"{opts}\n\n"
        f"⏱ <i>Time: {QUESTION_TIMER} seconds</i>"
    )

def build_result_text(q: dict, stats: dict) -> str:
    correct_letter = chr(65 + q["answer_idx"])
    correct_option = q["options"][q["answer_idx"]]
    total = stats["correct"] + stats["wrong"]
    lines = [
        f"✅ <b>Correct Answer: {correct_letter}. {correct_option}</b>\n",
        f"📊 ✅ {stats['correct']} correct │ ❌ {stats['wrong']} wrong │ 👥 {total} answered",
    ]
    if q.get("hint"):
        lines.append(f"\n💡 <b>Hint:</b> {q['hint']}")
    if q.get("explanation"):
        lines.append(f"📖 <b>Explanation:</b> {q['explanation']}")
    return "\n".join(lines)

def build_leaderboard_text(rows: list) -> str:
    if not rows:
        return "📊 <b>No participants recorded scores.</b>"
    lines = ["🏆 <b>FINAL LEADERBOARD</b>\n"]
    for i, r in enumerate(rows, 1):
        name = f"@{r['username']}" if r['username'] else r['first_name'] or "User"
        emoji = rank_emoji(i)
        total = r['correct'] + r['wrong']
        acc = accuracy_pct(r['correct'], total)
        lines.append(
            f"{emoji} <b>{name}</b>\n"
            f"   Score: <b>{r['score']}</b> pts │ ✅{r['correct']} ❌{r['wrong']} │ 🎯{acc}%"
        )
    return "\n".join(lines)

# ─── Database ─────────────────────────────────────────────────────────────────

class Database:
    def __init__(self):
        self._conn: Optional[aiosqlite.Connection] = None

    async def initialize(self):
        # Make sure directory exists
        db_dir = os.path.dirname(DB_PATH)
        if db_dir and not os.path.exists(db_dir):
            os.makedirs(db_dir, exist_ok=True)

        self._conn = await aiosqlite.connect(DB_PATH)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL")
        await self._conn.execute("PRAGMA foreign_keys=ON")
        await self._create_tables()
        await self._conn.commit()
        logger.info(f"Database ready: {DB_PATH}")

    async def close(self):
        if self._conn:
            await self._conn.close()

    async def _create_tables(self):
        await self._conn.executescript("""
        CREATE TABLE IF NOT EXISTS questions (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            created_by  INTEGER NOT NULL,
            question    TEXT    NOT NULL,
            options     TEXT    NOT NULL,
            answer_idx  INTEGER NOT NULL,
            hint        TEXT,
            explanation TEXT,
            category    TEXT DEFAULT 'general',
            created_at  DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS quiz_sessions (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id         INTEGER NOT NULL,
            thread_id       INTEGER,
            started_by      INTEGER NOT NULL,
            started_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
            ended_at        DATETIME,
            status          TEXT DEFAULT 'running',
            question_ids    TEXT NOT NULL,
            current_index   INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS user_answers (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id  INTEGER NOT NULL,
            user_id     INTEGER NOT NULL,
            username    TEXT,
            first_name  TEXT,
            question_id INTEGER NOT NULL,
            chosen_idx  INTEGER NOT NULL,
            is_correct  INTEGER NOT NULL,
            answered_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(session_id, user_id, question_id)
        );
        CREATE TABLE IF NOT EXISTS quiz_stats (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id  INTEGER NOT NULL,
            user_id     INTEGER NOT NULL,
            username    TEXT,
            first_name  TEXT,
            correct     INTEGER DEFAULT 0,
            wrong       INTEGER DEFAULT 0,
            score       INTEGER DEFAULT 0,
            UNIQUE(session_id, user_id)
        );
        """)

    def _parse_q(self, row) -> Dict:
        d = dict(row)
        d["options"] = json.loads(d["options"])
        return d

    async def add_question(self, created_by, question, options, answer_idx,
                           hint=None, explanation=None, category="general") -> int:
        cur = await self._conn.execute(
            "INSERT INTO questions (created_by,question,options,answer_idx,hint,explanation,category) VALUES (?,?,?,?,?,?,?)",
            (created_by, question, json.dumps(options), answer_idx, hint, explanation, category)
        )
        await self._conn.commit()
        return cur.lastrowid

    async def get_question(self, qid: int) -> Optional[Dict]:
        cur = await self._conn.execute("SELECT * FROM questions WHERE id=?", (qid,))
        row = await cur.fetchone()
        return self._parse_q(row) if row else None

    async def get_all_questions(self) -> List[Dict]:
        cur = await self._conn.execute("SELECT * FROM questions ORDER BY id")
        return [self._parse_q(r) for r in await cur.fetchall()]

    async def delete_question(self, qid: int) -> bool:
        cur = await self._conn.execute("DELETE FROM questions WHERE id=?", (qid,))
        await self._conn.commit()
        return cur.rowcount > 0

    async def count_questions(self) -> int:
        cur = await self._conn.execute("SELECT COUNT(*) FROM questions")
        return (await cur.fetchone())[0]

    async def create_session(self, chat_id, thread_id, started_by, question_ids) -> int:
        await self._conn.execute(
            "UPDATE quiz_sessions SET status='stopped' WHERE chat_id=? AND thread_id IS ? AND status='running'",
            (chat_id, thread_id)
        )
        cur = await self._conn.execute(
            "INSERT INTO quiz_sessions (chat_id,thread_id,started_by,question_ids,status) VALUES (?,?,?,?,'running')",
            (chat_id, thread_id, started_by, json.dumps(question_ids))
        )
        await self._conn.commit()
        return cur.lastrowid

    async def get_active_session(self, chat_id, thread_id) -> Optional[Dict]:
        cur = await self._conn.execute(
            "SELECT * FROM quiz_sessions WHERE chat_id=? AND thread_id IS ? AND status='running'",
            (chat_id, thread_id)
        )
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        d["question_ids"] = json.loads(d["question_ids"])
        return d

    async def get_session(self, session_id) -> Optional[Dict]:
        cur = await self._conn.execute("SELECT * FROM quiz_sessions WHERE id=?", (session_id,))
        row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        d["question_ids"] = json.loads(d["question_ids"])
        return d

    async def end_session(self, session_id, status="finished"):
        await self._conn.execute(
            "UPDATE quiz_sessions SET status=?,ended_at=CURRENT_TIMESTAMP WHERE id=?",
            (status, session_id)
        )
        await self._conn.commit()

    async def record_answer(self, session_id, user_id, username, first_name,
                            question_id, chosen_idx, is_correct) -> bool:
        try:
            await self._conn.execute(
                "INSERT INTO user_answers (session_id,user_id,username,first_name,question_id,chosen_idx,is_correct) VALUES (?,?,?,?,?,?,?)",
                (session_id, user_id, username, first_name, question_id, chosen_idx, int(is_correct))
            )
            if is_correct:
                await self._conn.execute(
                    """INSERT INTO quiz_stats (session_id,user_id,username,first_name,correct,score)
                       VALUES (?,?,?,?,1,10)
                       ON CONFLICT(session_id,user_id) DO UPDATE SET
                       correct=correct+1, score=score+10,
                       username=excluded.username, first_name=excluded.first_name""",
                    (session_id, user_id, username, first_name)
                )
            else:
                await self._conn.execute(
                    """INSERT INTO quiz_stats (session_id,user_id,username,first_name,wrong)
                       VALUES (?,?,?,?,1)
                       ON CONFLICT(session_id,user_id) DO UPDATE SET
                       wrong=wrong+1,
                       username=excluded.username, first_name=excluded.first_name""",
                    (session_id, user_id, username, first_name)
                )
            await self._conn.commit()
            return True
        except aiosqlite.IntegrityError:
            return False

    async def get_question_stats(self, session_id, question_id) -> Dict:
        cur = await self._conn.execute(
            "SELECT SUM(CASE WHEN is_correct=1 THEN 1 ELSE 0 END) as correct, SUM(CASE WHEN is_correct=0 THEN 1 ELSE 0 END) as wrong FROM user_answers WHERE session_id=? AND question_id=?",
            (session_id, question_id)
        )
        row = await cur.fetchone()
        return {"correct": row[0] or 0, "wrong": row[1] or 0}

    async def get_leaderboard(self, session_id, limit=15) -> List[Dict]:
        cur = await self._conn.execute(
            """SELECT user_id,username,first_name,correct,wrong,score,
               CASE WHEN (correct+wrong)>0 THEN ROUND(correct*100.0/(correct+wrong),1) ELSE 0 END as accuracy
               FROM quiz_stats WHERE session_id=?
               ORDER BY score DESC, accuracy DESC LIMIT ?""",
            (session_id, limit)
        )
        return [dict(r) for r in await cur.fetchall()]

    async def get_session_summary(self, session_id) -> Dict:
        cur = await self._conn.execute(
            "SELECT COUNT(DISTINCT user_id) as participants, SUM(correct) as total_correct, SUM(wrong) as total_wrong FROM quiz_stats WHERE session_id=?",
            (session_id,)
        )
        return dict(await cur.fetchone())


# ─── Quiz Manager ─────────────────────────────────────────────────────────────

SessionKey = Tuple[int, Optional[int]]

class QuizManager:
    def __init__(self, bot: Bot, db: Database):
        self.bot = bot
        self.db = db
        self._tasks: Dict[SessionKey, asyncio.Task] = {}
        self._q_msg_ids: Dict[SessionKey, int] = {}
        self._locks: Dict[SessionKey, asyncio.Lock] = {}

    def _key(self, chat_id, thread_id) -> SessionKey:
        return (chat_id, thread_id)

    def _lock(self, key: SessionKey) -> asyncio.Lock:
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    def is_active(self, chat_id, thread_id) -> bool:
        key = self._key(chat_id, thread_id)
        task = self._tasks.get(key)
        return task is not None and not task.done()

    async def start_quiz(self, chat_id, thread_id, started_by, question_ids):
        key = self._key(chat_id, thread_id)
        if key in self._tasks and not self._tasks[key].done():
            self._tasks[key].cancel()
        session_id = await self.db.create_session(chat_id, thread_id, started_by, question_ids)
        task = asyncio.create_task(self._run_quiz(key, session_id, question_ids))
        self._tasks[key] = task

    async def stop_quiz(self, chat_id, thread_id) -> bool:
        key = self._key(chat_id, thread_id)
        session = await self.db.get_active_session(chat_id, thread_id)
        if not session:
            return False
        if key in self._tasks and not self._tasks[key].done():
            self._tasks[key].cancel()
        await self.db.end_session(session["id"], "stopped")
        await self._send_final(chat_id, thread_id, session["id"], session["question_ids"])
        self._cleanup(key)
        return True

    async def handle_answer(self, session_id, chat_id, thread_id,
                            user_id, username, first_name,
                            question_id, chosen_idx) -> Optional[str]:
        key = self._key(chat_id, thread_id)
        async with self._lock(key):
            session = await self.db.get_session(session_id)
            if not session or session["status"] != "running":
                return None
            q = await self.db.get_question(question_id)
            if not q:
                return None
            is_correct = (chosen_idx == q["answer_idx"])
            recorded = await self.db.record_answer(
                session_id, user_id, username, first_name,
                question_id, chosen_idx, is_correct
            )
            if not recorded:
                return "duplicate"
            cl = chr(65 + chosen_idx)
            al = chr(65 + q["answer_idx"])
            if is_correct:
                return f"✅ Correct! <b>{cl}</b> is right. +10 pts"
            else:
                return f"❌ Wrong! You chose <b>{cl}</b>. Correct: <b>{al}</b>"

    def _build_kb(self, session_id, question_id, options) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(
                text=f"{chr(65+i)}. {opt}",
                callback_data=f"ans:{session_id}:{question_id}:{i}"
            )]
            for i, opt in enumerate(options)
        ])

    async def _send(self, chat_id, thread_id, text, reply_markup=None):
        kwargs = dict(chat_id=chat_id, text=text)
        if thread_id:
            kwargs["message_thread_id"] = thread_id
        if reply_markup:
            kwargs["reply_markup"] = reply_markup
        return await self.bot.send_message(**kwargs)

    async def _run_quiz(self, key: SessionKey, session_id: int, question_ids: list):
        chat_id, thread_id = key
        total = len(question_ids)
        try:
            for idx, q_id in enumerate(question_ids, 1):
                session = await self.db.get_session(session_id)
                if not session or session["status"] != "running":
                    break
                q = await self.db.get_question(q_id)
                if not q:
                    continue

                text = build_question_text(q, idx, total)
                kb = self._build_kb(session_id, q_id, q["options"])
                try:
                    msg = await self._send(chat_id, thread_id, text, kb)
                    self._q_msg_ids[key] = msg.message_id
                except Exception as e:
                    logger.error(f"Send question error: {e}")
                    continue

                await asyncio.sleep(QUESTION_TIMER)

                # Disable buttons
                try:
                    await self.bot.edit_message_reply_markup(
                        chat_id=chat_id,
                        message_id=self._q_msg_ids[key],
                        reply_markup=None
                    )
                except Exception:
                    pass

                # Show result
                stats = await self.db.get_question_stats(session_id, q_id)
                try:
                    await self._send(chat_id, thread_id, build_result_text(q, stats))
                except Exception as e:
                    logger.error(f"Send result error: {e}")

                if idx < total:
                    await asyncio.sleep(BETWEEN_DELAY)

            session = await self.db.get_session(session_id)
            if session and session["status"] == "running":
                await self.db.end_session(session_id, "finished")
                await self._send_final(chat_id, thread_id, session_id, question_ids)

        except asyncio.CancelledError:
            logger.info(f"Quiz cancelled: {key}")
        except Exception as e:
            logger.exception(f"Quiz loop error: {e}")
            try:
                await self._send(chat_id, thread_id, "⚠️ An error occurred. Quiz stopped.")
            except Exception:
                pass
        finally:
            self._cleanup(key)

    async def _send_final(self, chat_id, thread_id, session_id, question_ids):
        try:
            summary = await self.db.get_session_summary(session_id)
            leaderboard = await self.db.get_leaderboard(session_id, TOP_LEADERBOARD)
            participants = summary.get("participants") or 0
            total_correct = summary.get("total_correct") or 0
            total_wrong = summary.get("total_wrong") or 0
            overall_total = total_correct + total_wrong
            overall_acc = accuracy_pct(total_correct, overall_total)

            summary_text = (
                f"🎉 <b>QUIZ FINISHED!</b>\n\n"
                f"📋 Total Questions: <b>{len(question_ids)}</b>\n"
                f"👥 Participants: <b>{participants}</b>\n"
                f"✅ Total Correct: <b>{total_correct}</b>\n"
                f"❌ Total Wrong: <b>{total_wrong}</b>\n"
                f"🎯 Overall Accuracy: <b>{overall_acc}%</b>"
            )
            await self._send(chat_id, thread_id, summary_text)
            await asyncio.sleep(1)
            await self._send(chat_id, thread_id, build_leaderboard_text(leaderboard))
        except Exception as e:
            logger.error(f"Final results error: {e}")

    def _cleanup(self, key: SessionKey):
        self._tasks.pop(key, None)
        self._q_msg_ids.pop(key, None)
        self._locks.pop(key, None)


# ─── Permissions ──────────────────────────────────────────────────────────────

async def is_admin(bot: Bot, chat_id: int, user_id: int) -> bool:
    if user_id in SUPER_ADMINS:
        return True
    try:
        from aiogram.types import ChatMemberAdministrator, ChatMemberOwner
        member = await bot.get_chat_member(chat_id, user_id)
        return isinstance(member, (ChatMemberAdministrator, ChatMemberOwner))
    except Exception:
        return False

def is_dm_admin(user_id: int) -> bool:
    return user_id in SUPER_ADMINS or len(SUPER_ADMINS) == 0


# ─── FSM States ───────────────────────────────────────────────────────────────

class AddQ(StatesGroup):
    question    = State()
    options     = State()
    answer      = State()
    hint        = State()
    explanation = State()
    category    = State()


# ─── Routers ──────────────────────────────────────────────────────────────────

router = Router()
quiz_manager: Optional[QuizManager] = None
db: Optional[Database] = None

# ── /start /help ──────────────────────────────────────────────────────────────

HELP = """
🤖 <b>Quiz Bot Commands</b>

<b>Group (Admins only):</b>
/startquiz — Start quiz in this section
/stopquiz — Stop active quiz
/quizstats — Show question count

<b>Private DM:</b>
/addquestion — Add question (wizard)
/listquestions — List all questions
/deletequestion &lt;id&gt; — Delete question
/cancel — Cancel current action
"""

@router.message(CommandStart())
async def cmd_start(message: Message):
    await message.reply(f"👋 Hello <b>{message.from_user.first_name}</b>!\n{HELP}")

@router.message(Command("help"))
async def cmd_help(message: Message):
    await message.reply(HELP)

# ── /startquiz ────────────────────────────────────────────────────────────────

@router.message(Command("startquiz"))
async def cmd_start_quiz(message: Message, bot: Bot):
    if message.chat.type == "private":
        await message.reply("❌ Use /startquiz in a group.")
        return
    if not await is_admin(bot, message.chat.id, message.from_user.id):
        await message.reply("⛔ Admins only.")
        return

    thread_id = get_thread_id(message)
    if quiz_manager.is_active(message.chat.id, thread_id):
        await message.reply("⚠️ Quiz already running in this section!")
        return

    questions = await db.get_all_questions()
    if not questions:
        await message.reply("❌ No questions! Add via DM: /addquestion")
        return

    random.shuffle(questions)
    qids = [q["id"] for q in questions]
    location = f"topic #{thread_id}" if thread_id else "this group"

    await message.reply(
        f"🚀 <b>Quiz Starting!</b>\n\n"
        f"📋 Questions: <b>{len(qids)}</b>\n"
        f"⏱ Timer: <b>{QUESTION_TIMER}s</b> per question\n"
        f"📍 Scope: <b>{location}</b>\n\n"
        f"First question coming up!"
    )
    await quiz_manager.start_quiz(message.chat.id, thread_id, message.from_user.id, qids)

# ── /stopquiz ─────────────────────────────────────────────────────────────────

@router.message(Command("stopquiz"))
async def cmd_stop_quiz(message: Message, bot: Bot):
    if message.chat.type == "private":
        await message.reply("❌ Use /stopquiz in a group.")
        return
    if not await is_admin(bot, message.chat.id, message.from_user.id):
        await message.reply("⛔ Admins only.")
        return

    thread_id = get_thread_id(message)
    stopped = await quiz_manager.stop_quiz(message.chat.id, thread_id)
    if stopped:
        await message.reply("🛑 Quiz stopped. Results above.")
    else:
        await message.reply("ℹ️ No active quiz here.")

# ── /quizstats ────────────────────────────────────────────────────────────────

@router.message(Command("quizstats"))
async def cmd_stats(message: Message):
    count = await db.count_questions()
    await message.reply(f"📚 Total questions: <b>{count}</b>")

# ── Answer callback ───────────────────────────────────────────────────────────

@router.callback_query(F.data.startswith("ans:"))
async def handle_answer(callback: CallbackQuery, bot: Bot):
    user = callback.from_user
    if is_spam(user.id):
        await callback.answer("⏳ Too fast!", show_alert=False)
        return
    try:
        _, sid, qid, cidx = callback.data.split(":")
        session_id, question_id, chosen_idx = int(sid), int(qid), int(cidx)
    except Exception:
        await callback.answer("❌ Invalid.", show_alert=False)
        return

    chat_id = callback.message.chat.id
    thread_id = get_thread_id_cb(callback)

    result = await quiz_manager.handle_answer(
        session_id, chat_id, thread_id,
        user.id, user.username or "", user.first_name or "User",
        question_id, chosen_idx
    )
    if result is None:
        await callback.answer("⚠️ Quiz not active.", show_alert=False)
    elif result == "duplicate":
        await callback.answer("🔁 Already answered!", show_alert=True)
    else:
        await callback.answer(result, show_alert=True)

# ── Add Question FSM ──────────────────────────────────────────────────────────

@router.message(Command("addquestion"), F.chat.type == "private")
async def cmd_add_q(message: Message, state: FSMContext):
    if not is_dm_admin(message.from_user.id):
        await message.reply("⛔ Not authorized.")
        return
    await state.clear()
    await state.set_state(AddQ.question)
    await message.reply(
        "📝 <b>Add New Question</b>\n\n"
        "Step 1/6: Send the <b>question text</b>.\n"
        "Send /cancel to abort."
    )

@router.message(AddQ.question)
async def step_q(message: Message, state: FSMContext):
    if message.text and message.text.startswith("/"): return
    await state.update_data(question=message.text.strip())
    await state.set_state(AddQ.options)
    await message.reply(
        "✅ Got it!\n\n"
        "Step 2/6: Send <b>options</b> — one per line (2–4):\n\n"
        "<i>Example:\nParis\nLondon\nBerlin\nMadrid</i>"
    )

@router.message(AddQ.options)
async def step_opts(message: Message, state: FSMContext):
    if message.text and message.text.startswith("/"): return
    options = [l.strip() for l in message.text.strip().splitlines() if l.strip()]
    if len(options) < 2:
        await message.reply("❌ Need at least 2 options.")
        return
    options = options[:4]
    await state.update_data(options=options)
    await state.set_state(AddQ.answer)
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=f"{chr(65+i)}. {o}")] for i, o in enumerate(options)],
        resize_keyboard=True, one_time_keyboard=True
    )
    await message.reply("Step 3/6: Choose the <b>correct answer</b>:", reply_markup=kb)

@router.message(AddQ.answer)
async def step_ans(message: Message, state: FSMContext):
    if message.text and message.text.startswith("/"): return
    data = await state.get_data()
    options = data["options"]
    text = message.text.strip().upper()
    answer_idx = None
    for i, opt in enumerate(options):
        letter = chr(65 + i)
        if text == letter or text.startswith(f"{letter}.") or text == f"{letter}. {opt}".upper():
            answer_idx = i
            break
    if answer_idx is None and message.text.strip().isdigit():
        idx = int(message.text.strip()) - 1
        if 0 <= idx < len(options):
            answer_idx = idx
    if answer_idx is None:
        await message.reply(f"❌ Invalid. Choose A–{chr(65+len(options)-1)}.", reply_markup=ReplyKeyboardRemove())
        return
    await state.update_data(answer_idx=answer_idx)
    await state.set_state(AddQ.hint)
    await message.reply(
        f"✅ Answer: <b>{chr(65+answer_idx)}. {options[answer_idx]}</b>\n\n"
        "Step 4/6: Send a <b>hint</b> (or <code>-</code> to skip):",
        reply_markup=ReplyKeyboardRemove()
    )

@router.message(AddQ.hint)
async def step_hint(message: Message, state: FSMContext):
    if message.text and message.text.startswith("/"): return
    hint = None if message.text.strip() == "-" else message.text.strip()
    await state.update_data(hint=hint)
    await state.set_state(AddQ.explanation)
    await message.reply("Step 5/6: Send an <b>explanation</b> (or <code>-</code> to skip):")

@router.message(AddQ.explanation)
async def step_expl(message: Message, state: FSMContext):
    if message.text and message.text.startswith("/"): return
    expl = None if message.text.strip() == "-" else message.text.strip()
    await state.update_data(explanation=expl)
    await state.set_state(AddQ.category)
    await message.reply("Step 6/6: Send a <b>category</b> (or <code>-</code> for general):")

@router.message(AddQ.category)
async def step_cat(message: Message, state: FSMContext):
    if message.text and message.text.startswith("/"): return
    cat = "general" if message.text.strip() == "-" else message.text.strip()
    data = await state.get_data()
    await state.clear()
    try:
        qid = await db.add_question(
            created_by=message.from_user.id,
            question=data["question"],
            options=data["options"],
            answer_idx=data["answer_idx"],
            hint=data.get("hint"),
            explanation=data.get("explanation"),
            category=cat
        )
        opts_text = "\n".join(
            f"{'✅' if i==data['answer_idx'] else '▪️'} {chr(65+i)}. {o}"
            for i, o in enumerate(data["options"])
        )
        await message.reply(
            f"🎉 <b>Question #{qid} Added!</b>\n\n"
            f"❓ {data['question']}\n\n{opts_text}\n\n"
            f"💡 {data.get('hint') or '—'}\n"
            f"📖 {data.get('explanation') or '—'}\n"
            f"🏷 {cat}"
        )
    except Exception as e:
        logger.error(f"Save question error: {e}")
        await message.reply("❌ Error saving. Try again.")

# ── /cancel ───────────────────────────────────────────────────────────────────

@router.message(Command("cancel"), F.chat.type == "private")
async def cmd_cancel(message: Message, state: FSMContext):
    if await state.get_state():
        await state.clear()
        await message.reply("❌ Cancelled.", reply_markup=ReplyKeyboardRemove())
    else:
        await message.reply("Nothing to cancel.")

# ── /listquestions ────────────────────────────────────────────────────────────

@router.message(Command("listquestions"), F.chat.type == "private")
async def cmd_list(message: Message):
    if not is_dm_admin(message.from_user.id):
        await message.reply("⛔ Not authorized.")
        return
    questions = await db.get_all_questions()
    if not questions:
        await message.reply("📭 No questions yet.")
        return
    chunk = []
    for q in questions:
        correct = q["options"][q["answer_idx"]]
        chunk.append(f"<b>#{q['id']}</b> {q['question']}\n   ✅ {correct} │ 🏷 {q['category']}")
        if len(chunk) >= 10:
            await message.reply("\n\n".join(chunk))
            chunk = []
    if chunk:
        await message.reply("\n\n".join(chunk))
    await message.reply(f"📚 Total: <b>{len(questions)}</b>")

# ── /deletequestion ───────────────────────────────────────────────────────────

@router.message(Command("deletequestion"), F.chat.type == "private")
async def cmd_delete(message: Message):
    if not is_dm_admin(message.from_user.id):
        await message.reply("⛔ Not authorized.")
        return
    parts = message.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        await message.reply("Usage: /deletequestion <id>")
        return
    deleted = await db.delete_question(int(parts[1]))
    await message.reply(f"🗑 Deleted #{parts[1]}" if deleted else f"❌ Not found #{parts[1]}")


# ─── Main ─────────────────────────────────────────────────────────────────────

async def main():
    global quiz_manager, db

    logger.info("Starting Quiz Bot...")
    db = Database()
    await db.initialize()

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    quiz_manager = QuizManager(bot, db)

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("Bot is polling...")

    try:
        await dp.start_polling(bot)
    finally:
        await db.close()
        await bot.session.close()
        logger.info("Bot stopped.")


if __name__ == "__main__":
    asyncio.run(main())
