#!/usr/bin/env python3
"""
Advanced Telegram Quiz Bot - Native Poll Edition
Features:
  - Per-quiz configurable timer (10–120 seconds)
  - Live "recording answers" indicator during poll
  - First-answer-wins per user per question
  - Top-15 final leaderboard with rank medals
  - Per-question accuracy stats after each question
"""

import asyncio, json, logging, os, random, sys, time
from typing import Optional, Dict, List, Tuple

import aiosqlite
from aiogram import Bot, Dispatcher, Router, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    Message, CallbackQuery, PollAnswer,
    InlineKeyboardMarkup, InlineKeyboardButton,
    ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)-8s | %(message)s", stream=sys.stdout)
logging.getLogger("aiogram").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

BOT_TOKEN    = os.getenv("BOT_TOKEN", "")
DATABASE_URL = os.getenv("DATABASE_URL", "quiz_bot.db")
DEFAULT_TIMER= int(os.getenv("QUESTION_TIMER", "20"))   # fallback if quiz has no custom timer
DELAY        = float(os.getenv("BETWEEN_DELAY", "3"))
SUPER_ADMINS = [int(x) for x in os.getenv("SUPER_ADMINS", "").split(",") if x.strip().isdigit()]
DB_PATH      = DATABASE_URL.replace("sqlite+aiosqlite:///","").replace("sqlite:///","") \
                            .replace("sqlite+aiosqlite:////","/").replace("sqlite:////","/")

MIN_TIMER = 10
MAX_TIMER = 120

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN not set!")

_spam: Dict[int, float] = {}
def is_spam(uid):
    now = time.monotonic()
    if now - _spam.get(uid, 0) < 0.5: return True
    _spam[uid] = now; return False

def thread_id(msg: Message):
    return msg.message_thread_id if msg.is_topic_message else None

def thread_id_cb(cb: CallbackQuery):
    return cb.message.message_thread_id if cb.message and cb.message.is_topic_message else None

def acc(c, t):
    return round(c * 100 / t, 1) if t else 0.0

RANK = {1: "🥇", 2: "🥈", 3: "🥉"}
def remoji(r): return RANK.get(r, f"{r}.")

def leaderboard_text(rows):
    if not rows: return "📊 <b>No participants scored.</b>"
    lines = ["🏆 <b>FINAL LEADERBOARD — TOP 15</b>\n"]
    for i, r in enumerate(rows, 1):
        name = f"@{r['username']}" if r['username'] else r['first_name'] or "User"
        t = r['correct'] + r['wrong']
        lines.append(
            f"{remoji(i)} <b>{name}</b>\n"
            f"   🎯 Score: <b>{r['score']}</b> pts  │  ✅ {r['correct']}  ❌ {r['wrong']}  │  📈 {acc(r['correct'], t)}%"
        )
    return "\n".join(lines)

# ──────────────────────────────────────────────
#  DATABASE
# ──────────────────────────────────────────────
class DB:
    def __init__(self): self.c = None

    async def init(self):
        d = os.path.dirname(DB_PATH)
        if d and not os.path.exists(d): os.makedirs(d, exist_ok=True)
        self.c = await aiosqlite.connect(DB_PATH)
        self.c.row_factory = aiosqlite.Row
        await self.c.execute("PRAGMA journal_mode=WAL")
        await self.c.executescript("""
        CREATE TABLE IF NOT EXISTS quizzes(
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id    INTEGER NOT NULL,
            title       TEXT    NOT NULL,
            description TEXT,
            timer       INTEGER DEFAULT 20,
            created_at  DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS questions(
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            quiz_id     INTEGER NOT NULL,
            question    TEXT    NOT NULL,
            options     TEXT    NOT NULL,
            answer_idx  INTEGER NOT NULL,
            explanation TEXT,
            position    INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS sessions(
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            quiz_id      INTEGER NOT NULL,
            chat_id      INTEGER NOT NULL,
            thread_id    INTEGER,
            started_by   INTEGER NOT NULL,
            status       TEXT    DEFAULT 'running',
            question_ids TEXT    NOT NULL,
            current_idx  INTEGER DEFAULT 0,
            timer        INTEGER DEFAULT 20,
            started_at   DATETIME DEFAULT CURRENT_TIMESTAMP,
            ended_at     DATETIME
        );
        CREATE TABLE IF NOT EXISTS poll_map(
            poll_id     TEXT PRIMARY KEY,
            session_id  INTEGER NOT NULL,
            question_id INTEGER NOT NULL,
            chat_id     INTEGER NOT NULL,
            thread_id   INTEGER
        );
        CREATE TABLE IF NOT EXISTS answers(
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id  INTEGER NOT NULL,
            question_id INTEGER NOT NULL,
            user_id     INTEGER NOT NULL,
            username    TEXT,
            first_name  TEXT,
            chosen_idx  INTEGER NOT NULL,
            is_correct  INTEGER NOT NULL,
            UNIQUE(session_id, question_id, user_id)
        );
        CREATE TABLE IF NOT EXISTS stats(
            session_id  INTEGER NOT NULL,
            user_id     INTEGER NOT NULL,
            username    TEXT,
            first_name  TEXT,
            correct     INTEGER DEFAULT 0,
            wrong       INTEGER DEFAULT 0,
            score       INTEGER DEFAULT 0,
            PRIMARY KEY(session_id, user_id)
        );
        """)
        await self.c.commit()
        logger.info(f"DB ready: {DB_PATH}")

    async def close(self):
        if self.c: await self.c.close()

    # ── Quizzes ──
    async def create_quiz(self, owner_id, title, desc=None, timer=DEFAULT_TIMER):
        cur = await self.c.execute(
            "INSERT INTO quizzes(owner_id,title,description,timer)VALUES(?,?,?,?)",
            (owner_id, title, desc, timer)
        )
        await self.c.commit(); return cur.lastrowid

    async def get_quiz(self, qid):
        cur = await self.c.execute("SELECT * FROM quizzes WHERE id=?", (qid,))
        row = await cur.fetchone(); return dict(row) if row else None

    async def get_user_quizzes(self, uid):
        cur = await self.c.execute("SELECT * FROM quizzes WHERE owner_id=? ORDER BY id DESC", (uid,))
        return [dict(r) for r in await cur.fetchall()]

    async def delete_quiz(self, qid, uid):
        cur = await self.c.execute("DELETE FROM quizzes WHERE id=? AND owner_id=?", (qid, uid))
        await self.c.commit(); return cur.rowcount > 0

    # ── Questions ──
    async def add_question(self, quiz_id, question, options, answer_idx, explanation=None):
        cur = await self.c.execute("SELECT COUNT(*) FROM questions WHERE quiz_id=?", (quiz_id,))
        pos = (await cur.fetchone())[0]
        cur = await self.c.execute(
            "INSERT INTO questions(quiz_id,question,options,answer_idx,explanation,position)VALUES(?,?,?,?,?,?)",
            (quiz_id, question, json.dumps(options), answer_idx, explanation, pos)
        )
        await self.c.commit(); return cur.lastrowid

    async def get_questions(self, quiz_id):
        cur = await self.c.execute("SELECT * FROM questions WHERE quiz_id=? ORDER BY position", (quiz_id,))
        rows = await cur.fetchall()
        result = []
        for r in rows:
            d = dict(r); d["options"] = json.loads(d["options"]); result.append(d)
        return result

    async def get_question(self, qid):
        cur = await self.c.execute("SELECT * FROM questions WHERE id=?", (qid,))
        row = await cur.fetchone()
        if not row: return None
        d = dict(row); d["options"] = json.loads(d["options"]); return d

    async def count_questions(self, quiz_id):
        cur = await self.c.execute("SELECT COUNT(*) FROM questions WHERE quiz_id=?", (quiz_id,))
        return (await cur.fetchone())[0]

    # ── Sessions ──
    async def create_session(self, quiz_id, chat_id, tid, started_by, qids, timer):
        await self.c.execute(
            "UPDATE sessions SET status='stopped' WHERE chat_id=? AND thread_id IS ? AND status='running'",
            (chat_id, tid)
        )
        cur = await self.c.execute(
            "INSERT INTO sessions(quiz_id,chat_id,thread_id,started_by,question_ids,timer)VALUES(?,?,?,?,?,?)",
            (quiz_id, chat_id, tid, started_by, json.dumps(qids), timer)
        )
        await self.c.commit(); return cur.lastrowid

    async def get_active_session(self, chat_id, tid):
        cur = await self.c.execute(
            "SELECT * FROM sessions WHERE chat_id=? AND thread_id IS ? AND status='running'",
            (chat_id, tid)
        )
        row = await cur.fetchone()
        if not row: return None
        d = dict(row); d["question_ids"] = json.loads(d["question_ids"]); return d

    async def get_session(self, sid):
        cur = await self.c.execute("SELECT * FROM sessions WHERE id=?", (sid,))
        row = await cur.fetchone()
        if not row: return None
        d = dict(row); d["question_ids"] = json.loads(d["question_ids"]); return d

    async def end_session(self, sid, status="finished"):
        await self.c.execute(
            "UPDATE sessions SET status=?,ended_at=CURRENT_TIMESTAMP WHERE id=?",
            (status, sid)
        )
        await self.c.commit()

    # ── Poll map ──
    async def save_poll(self, poll_id, session_id, question_id, chat_id, tid):
        await self.c.execute(
            "INSERT OR REPLACE INTO poll_map(poll_id,session_id,question_id,chat_id,thread_id)VALUES(?,?,?,?,?)",
            (poll_id, session_id, question_id, chat_id, tid)
        )
        await self.c.commit()

    async def get_poll(self, poll_id):
        cur = await self.c.execute("SELECT * FROM poll_map WHERE poll_id=?", (poll_id,))
        row = await cur.fetchone(); return dict(row) if row else None

    # ── Answers & Stats ──
    async def record_answer(self, session_id, question_id, user_id, username, first_name, chosen_idx, is_correct):
        """Returns True if answer was recorded (first time), False if already answered."""
        try:
            await self.c.execute(
                "INSERT INTO answers(session_id,question_id,user_id,username,first_name,chosen_idx,is_correct)"
                "VALUES(?,?,?,?,?,?,?)",
                (session_id, question_id, user_id, username, first_name, chosen_idx, int(is_correct))
            )
            if is_correct:
                await self.c.execute(
                    "INSERT INTO stats(session_id,user_id,username,first_name,correct,score)VALUES(?,?,?,?,1,10) "
                    "ON CONFLICT(session_id,user_id) DO UPDATE SET "
                    "correct=correct+1,score=score+10,"
                    "username=excluded.username,first_name=excluded.first_name",
                    (session_id, user_id, username, first_name)
                )
            else:
                await self.c.execute(
                    "INSERT INTO stats(session_id,user_id,username,first_name,wrong)VALUES(?,?,?,?,1) "
                    "ON CONFLICT(session_id,user_id) DO UPDATE SET "
                    "wrong=wrong+1,"
                    "username=excluded.username,first_name=excluded.first_name",
                    (session_id, user_id, username, first_name)
                )
            await self.c.commit(); return True
        except aiosqlite.IntegrityError:
            return False  # Already answered this question

    async def get_q_stats(self, sid, qid):
        cur = await self.c.execute(
            "SELECT SUM(is_correct) as correct, SUM(1-is_correct) as wrong "
            "FROM answers WHERE session_id=? AND question_id=?",
            (sid, qid)
        )
        row = await cur.fetchone()
        return {"correct": row[0] or 0, "wrong": row[1] or 0}

    async def get_leaderboard(self, sid, limit=15):
        cur = await self.c.execute(
            "SELECT user_id,username,first_name,correct,wrong,score,"
            "CASE WHEN (correct+wrong)>0 THEN ROUND(correct*100.0/(correct+wrong),1) ELSE 0 END as accuracy "
            "FROM stats WHERE session_id=? ORDER BY score DESC,accuracy DESC LIMIT ?",
            (sid, limit)
        )
        return [dict(r) for r in await cur.fetchall()]

    async def get_summary(self, sid):
        cur = await self.c.execute(
            "SELECT COUNT(DISTINCT user_id) as p,SUM(correct) as tc,SUM(wrong) as tw "
            "FROM stats WHERE session_id=?",
            (sid,)
        )
        row = await cur.fetchone()
        return {"participants": row[0] or 0, "total_correct": row[1] or 0, "total_wrong": row[2] or 0}


# ──────────────────────────────────────────────
#  QUIZ MANAGER
# ──────────────────────────────────────────────
SessionKey = Tuple[int, Optional[int]]

class QuizManager:
    def __init__(self, bot, db):
        self.bot = bot
        self.db  = db
        self._tasks: Dict[SessionKey, asyncio.Task] = {}
        self._locks: Dict[SessionKey, asyncio.Lock] = {}

    def key(self, c, t): return (c, t)

    def lock(self, k):
        if k not in self._locks: self._locks[k] = asyncio.Lock()
        return self._locks[k]

    def is_active(self, c, t):
        k = self.key(c, t)
        task = self._tasks.get(k)
        return task is not None and not task.done()

    async def start(self, quiz_id, chat_id, tid, started_by, qids, timer):
        k = self.key(chat_id, tid)
        if k in self._tasks and not self._tasks[k].done():
            self._tasks[k].cancel()
        sid = await self.db.create_session(quiz_id, chat_id, tid, started_by, qids, timer)
        self._tasks[k] = asyncio.create_task(self._run(k, sid, qids, timer))

    async def stop(self, chat_id, tid):
        k = self.key(chat_id, tid)
        session = await self.db.get_active_session(chat_id, tid)
        if not session: return False
        if k in self._tasks and not self._tasks[k].done():
            self._tasks[k].cancel()
        await self.db.end_session(session["id"], "stopped")
        await self._send_final(chat_id, tid, session["id"], session["question_ids"])
        self._cleanup(k); return True

    async def handle_poll_answer(self, poll_answer: PollAnswer):
        info = await self.db.get_poll(poll_answer.poll_id)
        if not info or not poll_answer.option_ids: return

        session = await self.db.get_session(info["session_id"])
        if not session or session["status"] != "running": return

        q = await self.db.get_question(info["question_id"])
        if not q: return

        u = poll_answer.user
        chosen = poll_answer.option_ids[0]
        is_correct = (chosen == q["answer_idx"])

        recorded = await self.db.record_answer(
            info["session_id"], info["question_id"],
            u.id, u.username or "", u.first_name or "User",
            chosen, is_correct
        )
        # recorded=False means duplicate tap — Telegram may fire this multiple times; we silently ignore

    async def _send(self, chat_id, tid, **kw):
        if tid: kw["message_thread_id"] = tid
        return await self.bot.send_message(chat_id=chat_id, **kw)

    async def _edit(self, chat_id, message_id, text):
        try:
            await self.bot.edit_message_text(chat_id=chat_id, message_id=message_id, text=text)
        except Exception:
            pass  # message may already be deleted / unchanged

    async def _run(self, k: SessionKey, sid: int, qids: List[int], timer: int):
        chat_id, tid = k
        total = len(qids)

        try:
            for idx, qid in enumerate(qids, 1):
                s = await self.db.get_session(sid)
                if not s or s["status"] != "running": break

                q = await self.db.get_question(qid)
                if not q: continue

                # ── Question header ──
                try:
                    await self._send(chat_id, tid,
                        text=f"❓ <b>Question {idx}/{total}</b>  │  ⏱ <b>{timer}s</b> to answer")
                except Exception as e:
                    logger.error(f"Header err: {e}")

                # ── Send native quiz poll ──
                pkw = dict(
                    chat_id=chat_id,
                    question=q["question"][:300],
                    options=q["options"],
                    type="quiz",
                    correct_option_id=q["answer_idx"],
                    is_anonymous=False,
                    open_period=timer,          # ← per-quiz timer
                    protect_content=False
                )
                if q.get("explanation"): pkw["explanation"] = q["explanation"][:200]
                if tid: pkw["message_thread_id"] = tid

                try:
                    pm = await self.bot.send_poll(**pkw)
                    await self.db.save_poll(pm.poll.id, sid, qid, chat_id, tid)
                except Exception as e:
                    logger.error(f"Poll err: {e}"); continue

                # ── Live "recording" indicator ──
                try:
                    dot_msg = await self._send(
                        chat_id, tid,
                        text=f"🔴 <b>Recording answers…</b>  ⏳ <b>{timer}s</b> remaining\n"
                             f"<i>Tap an option in the poll above — only your first tap counts!</i>"
                    )
                    dot_mid = dot_msg.message_id
                except Exception:
                    dot_mid = None

                # ── Wait for poll to close ──
                await asyncio.sleep(timer + 1)

                # ── Update dot message to "closed" ──
                if dot_mid:
                    try:
                        await self.bot.edit_message_text(
                            chat_id=chat_id,
                            message_id=dot_mid,
                            text="⚫ <b>Poll closed.</b> Tallying results…"
                        )
                    except Exception:
                        pass

                # ── Per-question stats ──
                try:
                    st  = await self.db.get_q_stats(sid, qid)
                    tot = st["correct"] + st["wrong"]
                    await self._send(
                        chat_id, tid,
                        text=(
                            f"📊 <b>Q{idx} Results</b>\n\n"
                            f"✅ Correct : <b>{st['correct']}</b>\n"
                            f"❌ Wrong   : <b>{st['wrong']}</b>\n"
                            f"👥 Total   : <b>{tot}</b>\n"
                            f"🎯 Accuracy: <b>{acc(st['correct'], tot)}%</b>"
                        )
                    )
                except Exception as e:
                    logger.error(f"Stats err: {e}")

                if idx < total:
                    await asyncio.sleep(DELAY)

            # ── Finish ──
            s = await self.db.get_session(sid)
            if s and s["status"] == "running":
                await self.db.end_session(sid, "finished")
                await self._send_final(chat_id, tid, sid, qids)

        except asyncio.CancelledError:
            logger.info(f"Quiz cancelled: {k}")
        except Exception as e:
            logger.exception(f"Quiz loop err: {e}")
            try: await self._send(chat_id, tid, text="⚠️ An error occurred. Quiz stopped.")
            except: pass
        finally:
            self._cleanup(k)

    async def _send_final(self, chat_id, tid, sid, qids):
        try:
            sm = await self.db.get_summary(sid)
            lb = await self.db.get_leaderboard(sid, limit=15)
            tc, tw = sm["total_correct"], sm["total_wrong"]

            await self._send(
                chat_id, tid,
                text=(
                    f"🎉 <b>QUIZ FINISHED!</b>\n\n"
                    f"📋 Questions    : <b>{len(qids)}</b>\n"
                    f"👥 Participants : <b>{sm['participants']}</b>\n"
                    f"✅ Correct      : <b>{tc}</b>   ❌ Wrong: <b>{tw}</b>\n"
                    f"🎯 Overall Acc  : <b>{acc(tc, tc+tw)}%</b>"
                )
            )
            await asyncio.sleep(1)
            await self._send(chat_id, tid, text=leaderboard_text(lb))
        except Exception as e:
            logger.error(f"Final err: {e}")

    def _cleanup(self, k):
        self._tasks.pop(k, None)
        self._locks.pop(k, None)


# ──────────────────────────────────────────────
#  HELPERS
# ──────────────────────────────────────────────
async def is_admin(bot, chat_id, user_id):
    if user_id in SUPER_ADMINS: return True
    try:
        from aiogram.types import ChatMemberAdministrator, ChatMemberOwner
        m = await bot.get_chat_member(chat_id, user_id)
        return isinstance(m, (ChatMemberAdministrator, ChatMemberOwner))
    except:
        return False

def dm_allowed(uid): return not SUPER_ADMINS or uid in SUPER_ADMINS


# ──────────────────────────────────────────────
#  FSM STATES
# ──────────────────────────────────────────────
class CQ(StatesGroup):
    title       = State()
    description = State()
    timer       = State()   # ← NEW: ask timer after description

class AQ(StatesGroup):
    pick_quiz   = State()
    question    = State()
    options     = State()
    answer      = State()
    explanation = State()


# ──────────────────────────────────────────────
#  ROUTER & GLOBALS
# ──────────────────────────────────────────────
router = Router()
qm: Optional[QuizManager] = None
db: Optional[DB]          = None

HELP = """🤖 <b>Quiz Bot Commands</b>

<b>📝 Create &amp; Manage (in DM):</b>
/newquiz       — Create a new quiz (set custom timer)
/myquizzes     — List your quizzes
/addq          — Add questions to a quiz
/deletequiz &lt;id&gt; — Delete a quiz

<b>🎮 Run Quiz (in Group):</b>
/startquiz     — Pick &amp; start a quiz
/stopquiz      — Stop the running quiz

<b>ℹ️ Other:</b>
/help   — This message
/cancel — Cancel current action

<b>⏱ Timer:</b> Each quiz has its own timer (10–120 s).
Only the <b>first tap</b> on a poll option is counted per user."""


# ──────────────────────────────────────────────
#  START / HELP
# ──────────────────────────────────────────────
@router.message(CommandStart())
async def cmd_start(msg: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📝 Create New Quiz", callback_data="m:new")],
        [InlineKeyboardButton(text="📋 My Quizzes",      callback_data="m:list")],
        [InlineKeyboardButton(text="❓ Help",             callback_data="m:help")],
    ])
    await msg.reply(
        f"👋 Hello <b>{msg.from_user.first_name}</b>!\n\n"
        "I run interactive quizzes using <b>native Telegram quiz polls</b>.\n\n"
        "Get started:", reply_markup=kb
    )

@router.callback_query(F.data == "m:new")
async def m_new(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    if cb.message.chat.type != "private":
        await cb.message.reply("📩 Please use /newquiz in my DM."); return
    await _newquiz(cb.message, state, cb.from_user.id)

@router.callback_query(F.data == "m:list")
async def m_list(cb: CallbackQuery):
    await cb.answer(); await _myquizzes(cb.message, cb.from_user.id)

@router.callback_query(F.data == "m:help")
async def m_help(cb: CallbackQuery):
    await cb.answer(); await cb.message.reply(HELP)

@router.message(Command("help"))
async def cmd_help(msg: Message): await msg.reply(HELP)

@router.message(Command("cancel"))
async def cmd_cancel(msg: Message, state: FSMContext):
    if await state.get_state():
        await state.clear()
        await msg.reply("❌ Cancelled.", reply_markup=ReplyKeyboardRemove())
    else:
        await msg.reply("Nothing to cancel.")


# ──────────────────────────────────────────────
#  CREATE QUIZ  (title → description → timer)
# ──────────────────────────────────────────────
async def _newquiz(msg, state, uid):
    if not dm_allowed(uid): await msg.reply("⛔ Not authorized."); return
    await state.clear(); await state.set_state(CQ.title)
    await msg.reply(
        "🆕 <b>Create New Quiz</b>\n\n"
        "Step 1: Send the <b>title</b> of your quiz.\n\nSend /cancel to abort."
    )

@router.message(Command("newquiz"))
async def cmd_newquiz(msg: Message, state: FSMContext):
    if msg.chat.type != "private": await msg.reply("📩 Use /newquiz in my DM."); return
    await _newquiz(msg, state, msg.from_user.id)

@router.message(CQ.title)
async def cq_title(msg: Message, state: FSMContext):
    if msg.text and msg.text.startswith("/"): return
    t = msg.text.strip()
    if len(t) < 3: await msg.reply("❌ Title too short."); return
    await state.update_data(title=t); await state.set_state(CQ.description)
    await msg.reply(f"✅ Title: <b>{t}</b>\n\nStep 2: Send a <b>description</b> (or /skip):")

@router.message(Command("skip"), CQ.description)
async def cq_skip_desc(msg: Message, state: FSMContext):
    await state.update_data(description=None)
    await _ask_timer(msg, state)

@router.message(CQ.description)
async def cq_desc(msg: Message, state: FSMContext):
    if msg.text and msg.text.startswith("/"): return
    await state.update_data(description=msg.text.strip())
    await _ask_timer(msg, state)

async def _ask_timer(msg, state):
    """Ask user to pick a per-question timer."""
    await state.set_state(CQ.timer)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="10s", callback_data="timer:10"),
            InlineKeyboardButton(text="15s", callback_data="timer:15"),
            InlineKeyboardButton(text="20s", callback_data="timer:20"),
            InlineKeyboardButton(text="30s", callback_data="timer:30"),
        ],
        [
            InlineKeyboardButton(text="45s", callback_data="timer:45"),
            InlineKeyboardButton(text="60s", callback_data="timer:60"),
            InlineKeyboardButton(text="90s", callback_data="timer:90"),
            InlineKeyboardButton(text="120s",callback_data="timer:120"),
        ],
    ])
    await msg.reply(
        "⏱ <b>Step 3: Choose the timer per question</b>\n\n"
        f"Range: <b>{MIN_TIMER}–{MAX_TIMER} seconds</b>\n"
        "You can also type a custom number (e.g. <code>25</code>):",
        reply_markup=kb
    )

@router.callback_query(F.data.startswith("timer:"), CQ.timer)
async def cq_timer_btn(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    t = int(cb.data.split(":")[1])
    await _finish_create_quiz(cb.message, state, cb.from_user.id, t)

@router.message(CQ.timer)
async def cq_timer_text(msg: Message, state: FSMContext):
    if msg.text and msg.text.startswith("/"): return
    try:
        t = int(msg.text.strip())
    except ValueError:
        await msg.reply(f"❌ Please enter a number between {MIN_TIMER} and {MAX_TIMER}."); return
    if not (MIN_TIMER <= t <= MAX_TIMER):
        await msg.reply(f"❌ Timer must be between {MIN_TIMER} and {MAX_TIMER} seconds."); return
    await _finish_create_quiz(msg, state, msg.from_user.id, t)

async def _finish_create_quiz(msg, state, uid, timer):
    data = await state.get_data(); await state.clear()
    qid = await db.create_quiz(uid, data["title"], data.get("description"), timer)
    await msg.reply(
        f"🎉 Quiz <b>#{qid}: {data['title']}</b> created!\n"
        f"⏱ Timer: <b>{timer}s</b> per question\n\n"
        "Now add questions with /addq"
    )


# ──────────────────────────────────────────────
#  LIST / DELETE QUIZZES
# ──────────────────────────────────────────────
async def _myquizzes(msg, uid):
    qs = await db.get_user_quizzes(uid)
    if not qs: await msg.reply("📭 No quizzes yet.\nCreate one with /newquiz"); return
    lines = ["📋 <b>Your Quizzes:</b>\n"]
    for q in qs:
        cnt = await db.count_questions(q["id"])
        lines.append(
            f"<b>#{q['id']}</b> {q['title']}  ⏱{q.get('timer', DEFAULT_TIMER)}s\n"
            f"   📝 {cnt} questions"
            + (f"  │  {q['description']}" if q.get("description") else "")
        )
    await msg.reply("\n\n".join(lines))

@router.message(Command("myquizzes"))
async def cmd_myquizzes(msg: Message): await _myquizzes(msg, msg.from_user.id)

@router.message(Command("deletequiz"))
async def cmd_delquiz(msg: Message):
    if msg.chat.type != "private": await msg.reply("📩 Use in DM."); return
    parts = msg.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        await msg.reply("Usage: /deletequiz <id>\nGet IDs with /myquizzes"); return
    ok = await db.delete_quiz(int(parts[1]), msg.from_user.id)
    await msg.reply(f"🗑 Quiz #{parts[1]} deleted." if ok else f"❌ Quiz #{parts[1]} not found or not yours.")


# ──────────────────────────────────────────────
#  ADD QUESTIONS
# ──────────────────────────────────────────────
@router.message(Command("addq"))
async def cmd_addq(msg: Message, state: FSMContext):
    if msg.chat.type != "private": await msg.reply("📩 Use /addq in my DM."); return
    if not dm_allowed(msg.from_user.id): await msg.reply("⛔ Not authorized."); return
    qs = await db.get_user_quizzes(msg.from_user.id)
    if not qs: await msg.reply("❌ No quizzes yet. Create with /newquiz"); return
    if len(qs) == 1:
        await state.set_state(AQ.question)
        await state.update_data(quiz_id=qs[0]["id"], quiz_title=qs[0]["title"])
        await msg.reply(
            f"➕ <b>Adding question to: {qs[0]['title']}</b>\n\n"
            "Send the <b>question text</b>:\n(max 300 chars)\n\nSend /cancel to abort."
        )
        return
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=f"#{q['id']} {q['title']}")] for q in qs],
        resize_keyboard=True, one_time_keyboard=True
    )
    await state.set_state(AQ.pick_quiz)
    await msg.reply("Which quiz do you want to add a question to?", reply_markup=kb)

@router.message(AQ.pick_quiz)
async def aq_pick(msg: Message, state: FSMContext):
    t = msg.text.strip(); qid = None
    if t.startswith("#"):
        try: qid = int(t.split()[0][1:])
        except: pass
    if not qid: await msg.reply("❌ Pick from the buttons.", reply_markup=ReplyKeyboardRemove()); return
    q = await db.get_quiz(qid)
    if not q or q["owner_id"] != msg.from_user.id:
        await msg.reply("❌ Quiz not found.", reply_markup=ReplyKeyboardRemove()); return
    await state.update_data(quiz_id=qid, quiz_title=q["title"])
    await state.set_state(AQ.question)
    await msg.reply(f"➕ <b>Adding question to: {q['title']}</b>\n\nSend the <b>question text</b>:", reply_markup=ReplyKeyboardRemove())

@router.message(AQ.question)
async def aq_q(msg: Message, state: FSMContext):
    if msg.text and msg.text.startswith("/"): return
    t = msg.text.strip()
    if len(t) < 3: await msg.reply("❌ Too short."); return
    if len(t) > 300: await msg.reply("❌ Max 300 chars for Telegram polls."); return
    await state.update_data(question=t); await state.set_state(AQ.options)
    await msg.reply(
        "✅ Question saved!\n\n"
        "Send <b>answer options</b> — one per line (2–4 options):\n\n"
        "<i>Example:\nParis\nLondon\nBerlin\nMadrid</i>"
    )

@router.message(AQ.options)
async def aq_opts(msg: Message, state: FSMContext):
    if msg.text and msg.text.startswith("/"): return
    opts = [l.strip() for l in msg.text.strip().splitlines() if l.strip()]
    if len(opts) < 2: await msg.reply("❌ Need at least 2 options."); return
    opts = opts[:4]
    for o in opts:
        if len(o) > 100: await msg.reply(f"❌ Option too long (max 100 chars):\n{o[:60]}..."); return
    await state.update_data(options=opts); await state.set_state(AQ.answer)
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=f"{chr(65+i)}. {o}")] for i, o in enumerate(opts)],
        resize_keyboard=True, one_time_keyboard=True
    )
    await msg.reply("✅ Options saved!\n\nPick the <b>correct answer</b>:", reply_markup=kb)

@router.message(AQ.answer)
async def aq_ans(msg: Message, state: FSMContext):
    if msg.text and msg.text.startswith("/"): return
    data = await state.get_data(); opts = data["options"]
    t = msg.text.strip().upper(); ai = None
    for i, o in enumerate(opts):
        l = chr(65 + i)
        if t == l or t.startswith(f"{l}.") or t == f"{l}. {o}".upper():
            ai = i; break
    if ai is None and msg.text.strip().isdigit():
        idx = int(msg.text.strip()) - 1
        if 0 <= idx < len(opts): ai = idx
    if ai is None:
        await msg.reply(f"❌ Invalid. Choose A–{chr(64+len(opts))}.", reply_markup=ReplyKeyboardRemove()); return
    await state.update_data(answer_idx=ai); await state.set_state(AQ.explanation)
    await msg.reply(
        f"✅ Correct answer: <b>{chr(65+ai)}. {opts[ai]}</b>\n\n"
        "Send an <b>explanation</b> (shown after poll closes) or /skip:",
        reply_markup=ReplyKeyboardRemove()
    )

@router.message(Command("skip"), AQ.explanation)
async def aq_skip(msg: Message, state: FSMContext): await _save_q(msg, state, None)

@router.message(AQ.explanation)
async def aq_expl(msg: Message, state: FSMContext):
    if msg.text and msg.text.startswith("/"): return
    await _save_q(msg, state, msg.text.strip()[:200])

async def _save_q(msg, state, expl):
    data = await state.get_data(); await state.clear()
    try:
        qid = await db.add_question(data["quiz_id"], data["question"], data["options"], data["answer_idx"], expl)
        cnt = await db.count_questions(data["quiz_id"])
        opts = "\n".join(
            f"{'✅' if i == data['answer_idx'] else '▪️'} {chr(65+i)}. {o}"
            for i, o in enumerate(data["options"])
        )
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="➕ Add Another Question", callback_data=f"aa:{data['quiz_id']}")],
            [InlineKeyboardButton(text="✅ Done",                  callback_data="done")],
        ])
        await msg.reply(
            f"🎉 <b>Question #{qid} Added!</b>\n\n"
            f"❓ {data['question']}\n\n{opts}\n\n"
            f"{'📖 ' + expl if expl else ''}\n\n"
            f"📊 Quiz now has <b>{cnt}</b> question(s).",
            reply_markup=kb
        )
    except Exception as e:
        logger.error(e); await msg.reply("❌ Error saving. Try again.")

@router.callback_query(F.data.startswith("aa:"))
async def cb_aa(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    qid = int(cb.data.split(":")[1]); q = await db.get_quiz(qid)
    if not q: await cb.message.reply("❌ Quiz not found."); return
    await state.set_state(AQ.question)
    await state.update_data(quiz_id=qid, quiz_title=q["title"])
    await cb.message.reply(f"➕ <b>Adding another question to: {q['title']}</b>\n\nSend the <b>question text</b>:")

@router.callback_query(F.data == "done")
async def cb_done(cb: CallbackQuery):
    await cb.answer("✅ Done!")
    await cb.message.reply("✅ Done adding questions!\n\nRun your quiz in any group with /startquiz")


# ──────────────────────────────────────────────
#  START / STOP QUIZ  (group commands)
# ──────────────────────────────────────────────
@router.message(Command("startquiz"))
async def cmd_startquiz(msg: Message, bot: Bot):
    if msg.chat.type == "private": await msg.reply("❌ Use /startquiz in a group."); return
    if not await is_admin(bot, msg.chat.id, msg.from_user.id):
        await msg.reply("⛔ Admins only."); return
    tid = thread_id(msg)
    if qm.is_active(msg.chat.id, tid):
        await msg.reply("⚠️ Quiz already running here!"); return

    qs = await db.get_user_quizzes(msg.from_user.id)
    valid = [(q, await db.count_questions(q["id"])) for q in qs if await db.count_questions(q["id"]) > 0]
    if not valid:
        await msg.reply(
            "❌ No quizzes with questions!\n\n"
            "📩 Go to my DM:\n1. /newquiz\n2. /addq"
        ); return

    if len(valid) == 1:
        await _launch(msg, valid[0][0], valid[0][1], tid); return

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"📋 #{q['id']} {q['title']} ({c} Qs │ ⏱{q.get('timer', DEFAULT_TIMER)}s)",
            callback_data=f"sq:{q['id']}:{msg.from_user.id}"
        )]
        for q, c in valid
    ])
    await msg.reply("Choose which quiz to start:", reply_markup=kb)

@router.callback_query(F.data.startswith("sq:"))
async def cb_sq(cb: CallbackQuery, bot: Bot):
    _, qid_s, uid_s = cb.data.split(":")
    qid = int(qid_s); uid = int(uid_s)
    if cb.from_user.id != uid:
        await cb.answer("❌ Only the person who typed /startquiz can select.", show_alert=True); return
    await cb.answer()
    chat_id = cb.message.chat.id; tid = thread_id_cb(cb)
    if qm.is_active(chat_id, tid):
        await cb.message.reply("⚠️ Quiz already running!"); return
    q = await db.get_quiz(qid)
    if not q: await cb.message.reply("❌ Quiz not found."); return
    cnt = await db.count_questions(qid)
    await _launch(cb.message, q, cnt, tid)

async def _launch(msg, quiz, cnt, tid):
    qs   = await db.get_questions(quiz["id"])
    qids = [q["id"] for q in qs]
    timer = quiz.get("timer", DEFAULT_TIMER)
    loc   = f"topic #{tid}" if tid else "this group"

    skw = dict(
        chat_id=msg.chat.id,
        text=(
            f"🚀 <b>Quiz Starting!</b>\n\n"
            f"📋 <b>{quiz['title']}</b>\n"
            + (f"📝 {quiz['description']}\n" if quiz.get("description") else "") +
            f"\n❓ Questions : <b>{cnt}</b>\n"
            f"⏱ Timer     : <b>{timer}s</b> per question\n"
            f"📍 Scope     : <b>{loc}</b>\n"
            f"🔴 First tap on an option counts — no changing answers!\n\n"
            "Get ready… 🎯"
        )
    )
    if tid: skw["message_thread_id"] = tid
    await msg.bot.send_message(**skw)
    await qm.start(quiz["id"], msg.chat.id, tid, msg.from_user.id, qids, timer)

@router.message(Command("stopquiz"))
async def cmd_stopquiz(msg: Message, bot: Bot):
    if msg.chat.type == "private": await msg.reply("❌ Use in a group."); return
    if not await is_admin(bot, msg.chat.id, msg.from_user.id):
        await msg.reply("⛔ Admins only."); return
    tid = thread_id(msg)
    ok  = await qm.stop(msg.chat.id, tid)
    await msg.reply("🛑 Quiz stopped. See results above." if ok else "ℹ️ No active quiz here.")


# ──────────────────────────────────────────────
#  POLL ANSWER HANDLER
# ──────────────────────────────────────────────
@router.poll_answer()
async def on_poll_answer(pa: PollAnswer):
    try:
        await qm.handle_poll_answer(pa)
    except Exception as e:
        logger.error(f"Poll answer err: {e}")


# ──────────────────────────────────────────────
#  MAIN
# ──────────────────────────────────────────────
async def main():
    global qm, db
    logger.info("Starting Quiz Bot…")
    db  = DB(); await db.init()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    qm  = QuizManager(bot, db)
    dp  = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)
    await bot.delete_webhook(drop_pending_updates=True)
    logger.info("Bot is polling…")
    try:
        await dp.start_polling(bot, allowed_updates=["message", "callback_query", "poll_answer"])
    finally:
        await db.close()
        await bot.session.close()
        logger.info("Bot stopped.")

if __name__ == "__main__":
    asyncio.run(main())
