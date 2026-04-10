#!/usr/bin/env python3
"""
Advanced Telegram Quiz Bot - Complete Edition
Features:
  - Multiple quiz sets — inline picker to choose which one to run
  - Per-quiz configurable timer (10–120s)
  - Photo questions — image shown before poll
  - Question creation via forwarded Telegram quiz polls (auto-parsed)
  - Manual question creation (text + options + optional photo)
  - Live "recording answers" indicator during poll
  - First-answer-wins, duplicate-tap protection
  - Per-question stats after each question closes
  - Top-15 final leaderboard with medals
  - Forum/topic group support (each topic is independent)
"""

import asyncio, json, logging, os, sys, time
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

BOT_TOKEN     = os.getenv("BOT_TOKEN", "")
DATABASE_URL  = os.getenv("DATABASE_URL", "quiz_bot.db")
DEFAULT_TIMER = int(os.getenv("QUESTION_TIMER", "20"))
DELAY         = float(os.getenv("BETWEEN_DELAY", "3"))
SUPER_ADMINS  = [int(x) for x in os.getenv("SUPER_ADMINS", "").split(",") if x.strip().isdigit()]
DB_PATH       = DATABASE_URL.replace("sqlite+aiosqlite:///", "").replace("sqlite:///", "") \
                             .replace("sqlite+aiosqlite:////", "/").replace("sqlite:////", "/")

MIN_TIMER = 10
MAX_TIMER = 120

if not BOT_TOKEN:
    raise ValueError("BOT_TOKEN not set!")

# ── Spam guard ──
_spam: Dict[int, float] = {}
def is_spam(uid):
    now = time.monotonic()
    if now - _spam.get(uid, 0) < 0.5: return True
    _spam[uid] = now; return False

# ── Thread/topic helpers ──
def thread_id(msg: Message):
    return msg.message_thread_id if msg.is_topic_message else None

def thread_id_cb(cb: CallbackQuery):
    return cb.message.message_thread_id if cb.message and cb.message.is_topic_message else None

# ── Formatting helpers ──
def acc(c, t): return round(c * 100 / t, 1) if t else 0.0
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


# ══════════════════════════════════════════════════════════════
#  DATABASE
# ══════════════════════════════════════════════════════════════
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
            photo_id    TEXT,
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
            "INSERT INTO quizzes(owner_id,title,description,timer) VALUES(?,?,?,?)",
            (owner_id, title, desc, timer)
        )
        await self.c.commit()
        return cur.lastrowid

    async def get_quiz(self, qid):
        cur = await self.c.execute("SELECT * FROM quizzes WHERE id=?", (qid,))
        row = await cur.fetchone()
        return dict(row) if row else None

    async def get_user_quizzes(self, uid):
        cur = await self.c.execute(
            "SELECT * FROM quizzes WHERE owner_id=? ORDER BY id DESC", (uid,)
        )
        return [dict(r) for r in await cur.fetchall()]

    async def delete_quiz(self, qid, uid):
        cur = await self.c.execute(
            "DELETE FROM quizzes WHERE id=? AND owner_id=?", (qid, uid)
        )
        await self.c.commit()
        return cur.rowcount > 0

    # ── Questions ──
    async def add_question(self, quiz_id, question, options, answer_idx, explanation=None, photo_id=None):
        cur = await self.c.execute("SELECT COUNT(*) FROM questions WHERE quiz_id=?", (quiz_id,))
        pos = (await cur.fetchone())[0]
        cur = await self.c.execute(
            "INSERT INTO questions(quiz_id,question,options,answer_idx,explanation,photo_id,position)"
            " VALUES(?,?,?,?,?,?,?)",
            (quiz_id, question, json.dumps(options), answer_idx, explanation, photo_id, pos)
        )
        await self.c.commit()
        return cur.lastrowid

    async def get_questions(self, quiz_id):
        cur = await self.c.execute(
            "SELECT * FROM questions WHERE quiz_id=? ORDER BY position", (quiz_id,)
        )
        rows = await cur.fetchall()
        result = []
        for r in rows:
            d = dict(r)
            d["options"] = json.loads(d["options"])
            result.append(d)
        return result

    async def get_question(self, qid):
        cur = await self.c.execute("SELECT * FROM questions WHERE id=?", (qid,))
        row = await cur.fetchone()
        if not row: return None
        d = dict(row)
        d["options"] = json.loads(d["options"])
        return d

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
            "INSERT INTO sessions(quiz_id,chat_id,thread_id,started_by,question_ids,timer)"
            " VALUES(?,?,?,?,?,?)",
            (quiz_id, chat_id, tid, started_by, json.dumps(qids), timer)
        )
        await self.c.commit()
        return cur.lastrowid

    async def get_active_session(self, chat_id, tid):
        cur = await self.c.execute(
            "SELECT * FROM sessions WHERE chat_id=? AND thread_id IS ? AND status='running'",
            (chat_id, tid)
        )
        row = await cur.fetchone()
        if not row: return None
        d = dict(row)
        d["question_ids"] = json.loads(d["question_ids"])
        return d

    async def get_session(self, sid):
        cur = await self.c.execute("SELECT * FROM sessions WHERE id=?", (sid,))
        row = await cur.fetchone()
        if not row: return None
        d = dict(row)
        d["question_ids"] = json.loads(d["question_ids"])
        return d

    async def end_session(self, sid, status="finished"):
        await self.c.execute(
            "UPDATE sessions SET status=?,ended_at=CURRENT_TIMESTAMP WHERE id=?", (status, sid)
        )
        await self.c.commit()

    # ── Poll map ──
    async def save_poll(self, poll_id, session_id, question_id, chat_id, tid):
        await self.c.execute(
            "INSERT OR REPLACE INTO poll_map(poll_id,session_id,question_id,chat_id,thread_id)"
            " VALUES(?,?,?,?,?)",
            (poll_id, session_id, question_id, chat_id, tid)
        )
        await self.c.commit()

    async def get_poll(self, poll_id):
        cur = await self.c.execute("SELECT * FROM poll_map WHERE poll_id=?", (poll_id,))
        row = await cur.fetchone()
        return dict(row) if row else None

    # ── Answers & Stats ──
    async def record_answer(self, session_id, question_id, user_id, username, first_name, chosen_idx, is_correct):
        """Returns True if recorded (first answer), False if duplicate tap."""
        try:
            await self.c.execute(
                "INSERT INTO answers(session_id,question_id,user_id,username,first_name,chosen_idx,is_correct)"
                " VALUES(?,?,?,?,?,?,?)",
                (session_id, question_id, user_id, username, first_name, chosen_idx, int(is_correct))
            )
            if is_correct:
                await self.c.execute(
                    "INSERT INTO stats(session_id,user_id,username,first_name,correct,score)"
                    " VALUES(?,?,?,?,1,10)"
                    " ON CONFLICT(session_id,user_id) DO UPDATE SET"
                    " correct=correct+1, score=score+10,"
                    " username=excluded.username, first_name=excluded.first_name",
                    (session_id, user_id, username, first_name)
                )
            else:
                await self.c.execute(
                    "INSERT INTO stats(session_id,user_id,username,first_name,wrong)"
                    " VALUES(?,?,?,?,1)"
                    " ON CONFLICT(session_id,user_id) DO UPDATE SET"
                    " wrong=wrong+1,"
                    " username=excluded.username, first_name=excluded.first_name",
                    (session_id, user_id, username, first_name)
                )
            await self.c.commit()
            return True
        except aiosqlite.IntegrityError:
            return False  # duplicate tap, silently ignored

    async def get_q_stats(self, sid, qid):
        cur = await self.c.execute(
            "SELECT SUM(is_correct) as correct, SUM(1-is_correct) as wrong"
            " FROM answers WHERE session_id=? AND question_id=?",
            (sid, qid)
        )
        row = await cur.fetchone()
        return {"correct": row[0] or 0, "wrong": row[1] or 0}

    async def get_leaderboard(self, sid, limit=15):
        cur = await self.c.execute(
            "SELECT user_id, username, first_name, correct, wrong, score,"
            " CASE WHEN (correct+wrong)>0 THEN ROUND(correct*100.0/(correct+wrong),1) ELSE 0 END as accuracy"
            " FROM stats WHERE session_id=? ORDER BY score DESC, accuracy DESC LIMIT ?",
            (sid, limit)
        )
        return [dict(r) for r in await cur.fetchall()]

    async def get_summary(self, sid):
        cur = await self.c.execute(
            "SELECT COUNT(DISTINCT user_id) as p, SUM(correct) as tc, SUM(wrong) as tw"
            " FROM stats WHERE session_id=?",
            (sid,)
        )
        row = await cur.fetchone()
        return {"participants": row[0] or 0, "total_correct": row[1] or 0, "total_wrong": row[2] or 0}


# ══════════════════════════════════════════════════════════════
#  QUIZ MANAGER
# ══════════════════════════════════════════════════════════════
SessionKey = Tuple[int, Optional[int]]

class QuizManager:
    def __init__(self, bot, db):
        self.bot = bot
        self.db  = db
        self._tasks: Dict[SessionKey, asyncio.Task] = {}
        self._locks: Dict[SessionKey, asyncio.Lock] = {}

    def key(self, c, t): return (c, t)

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
        self._cleanup(k)
        return True

    async def handle_poll_answer(self, poll_answer: PollAnswer):
        info = await self.db.get_poll(poll_answer.poll_id)
        if not info or not poll_answer.option_ids: return
        session = await self.db.get_session(info["session_id"])
        if not session or session["status"] != "running": return
        q = await self.db.get_question(info["question_id"])
        if not q: return
        u = poll_answer.user
        chosen = poll_answer.option_ids[0]
        await self.db.record_answer(
            info["session_id"], info["question_id"],
            u.id, u.username or "", u.first_name or "User",
            chosen, chosen == q["answer_idx"]
        )

    async def _send(self, chat_id, tid, **kw):
        if tid: kw["message_thread_id"] = tid
        return await self.bot.send_message(chat_id=chat_id, **kw)

    async def _run(self, k: SessionKey, sid: int, qids: List[int], timer: int):
        chat_id, tid = k
        total = len(qids)
        try:
            for idx, qid in enumerate(qids, 1):
                s = await self.db.get_session(sid)
                if not s or s["status"] != "running": break

                q = await self.db.get_question(qid)
                if not q: continue

                # ── 1. Question header ──
                try:
                    await self._send(chat_id, tid,
                        text=f"❓ <b>Question {idx}/{total}</b>  │  ⏱ <b>{timer}s</b> to answer")
                except Exception as e:
                    logger.error(f"Header err: {e}")

                # ── 2. Photo (if this question has one) ──
                if q.get("photo_id"):
                    try:
                        pkw = dict(
                            chat_id=chat_id,
                            photo=q["photo_id"],
                            caption="🖼 <b>Look at this image carefully before answering!</b>"
                        )
                        if tid: pkw["message_thread_id"] = tid
                        await self.bot.send_photo(**pkw)
                        await asyncio.sleep(1.5)   # brief pause so users can see photo
                    except Exception as e:
                        logger.error(f"Photo err: {e}")

                # ── 3. Native quiz poll ──
                pkw = dict(
                    chat_id=chat_id,
                    question=q["question"][:300],
                    options=q["options"],
                    type="quiz",
                    correct_option_id=q["answer_idx"],
                    is_anonymous=False,
                    open_period=timer,
                    protect_content=False
                )
                if q.get("explanation"): pkw["explanation"] = q["explanation"][:200]
                if tid: pkw["message_thread_id"] = tid

                try:
                    pm = await self.bot.send_poll(**pkw)
                    await self.db.save_poll(pm.poll.id, sid, qid, chat_id, tid)
                except Exception as e:
                    logger.error(f"Poll err: {e}")
                    continue

                # ── 4. Live "recording" indicator ──
                dot_mid = None
                try:
                    dot_msg = await self._send(chat_id, tid,
                        text=f"🔴 <b>Recording answers…</b>  ⏳ <b>{timer}s</b> remaining\n"
                             f"<i>Tap an option above — only your first tap counts!</i>")
                    dot_mid = dot_msg.message_id
                except Exception as e:
                    logger.error(f"Dot msg err: {e}")

                # ── 5. Wait for poll to expire ──
                await asyncio.sleep(timer + 1)

                # ── 6. Update dot → closed ──
                if dot_mid:
                    try:
                        await self.bot.edit_message_text(
                            chat_id=chat_id, message_id=dot_mid,
                            text="⚫ <b>Poll closed.</b> Tallying results…")
                    except Exception: pass

                # ── 7. Per-question stats ──
                try:
                    st  = await self.db.get_q_stats(sid, qid)
                    tot = st["correct"] + st["wrong"]
                    await self._send(chat_id, tid,
                        text=(f"📊 <b>Q{idx} Results</b>\n\n"
                              f"✅ Correct : <b>{st['correct']}</b>\n"
                              f"❌ Wrong   : <b>{st['wrong']}</b>\n"
                              f"👥 Total   : <b>{tot}</b>\n"
                              f"🎯 Accuracy: <b>{acc(st['correct'], tot)}%</b>"))
                except Exception as e:
                    logger.error(f"Stats err: {e}")

                if idx < total:
                    await asyncio.sleep(DELAY)

            # ── Wrap up ──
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
            await self._send(chat_id, tid,
                text=(f"🎉 <b>QUIZ FINISHED!</b>\n\n"
                      f"📋 Questions    : <b>{len(qids)}</b>\n"
                      f"👥 Participants : <b>{sm['participants']}</b>\n"
                      f"✅ Correct      : <b>{tc}</b>   ❌ Wrong: <b>{tw}</b>\n"
                      f"🎯 Overall Acc  : <b>{acc(tc, tc+tw)}%</b>"))
            await asyncio.sleep(1)
            await self._send(chat_id, tid, text=leaderboard_text(lb))
        except Exception as e:
            logger.error(f"Final err: {e}")

    def _cleanup(self, k):
        self._tasks.pop(k, None)
        self._locks.pop(k, None)


# ══════════════════════════════════════════════════════════════
#  HELPERS
# ══════════════════════════════════════════════════════════════
async def is_admin(bot, chat_id, user_id):
    if user_id in SUPER_ADMINS: return True
    try:
        from aiogram.types import ChatMemberAdministrator, ChatMemberOwner
        m = await bot.get_chat_member(chat_id, user_id)
        return isinstance(m, (ChatMemberAdministrator, ChatMemberOwner))
    except: return False

def dm_allowed(uid): return not SUPER_ADMINS or uid in SUPER_ADMINS


# ══════════════════════════════════════════════════════════════
#  FSM STATES
# ══════════════════════════════════════════════════════════════
class CQ(StatesGroup):
    """Create Quiz flow."""
    title       = State()
    description = State()
    timer       = State()

class AQ(StatesGroup):
    """Add Question flow."""
    pick_quiz   = State()   # only if user has multiple quizzes
    method      = State()   # manual or forward-poll
    # ── manual flow ──
    photo       = State()
    question    = State()
    options     = State()
    answer      = State()
    explanation = State()
    # ── forward-poll flow ──
    awaiting_poll = State()


# ══════════════════════════════════════════════════════════════
#  ROUTER & GLOBALS
# ══════════════════════════════════════════════════════════════
router = Router()
qm: Optional[QuizManager] = None
db: Optional[DB]           = None

HELP = """🤖 <b>Quiz Bot — Complete Feature Guide</b>

<b>📝 Create &amp; Manage (DM only):</b>
/newquiz           — Create a new quiz set
/myquizzes         — List all your quiz sets
/addq              — Add questions to a quiz set
/deletequiz &lt;id&gt;  — Delete a quiz set

<b>🎮 Run Quiz (Group only — admins):</b>
/startquiz  — Pick a quiz set from your list &amp; start it
/stopquiz   — Stop running quiz &amp; show leaderboard now

<b>ℹ️ Other:</b>
/help   — This message
/cancel — Cancel current action

━━━━━━━━━━━━━━━━━━━━━
<b>➕ Two ways to add questions:</b>

1️⃣ <b>Manual</b>
   • Optionally attach a photo (shown before poll)
   • Type question text
   • Type 2–4 options (one per line)
   • Pick the correct answer
   • Optional explanation (shown after poll closes)

2️⃣ <b>Forward a Telegram Quiz Poll</b>
   • Forward any existing quiz-type poll to the bot
   • Bot auto-reads question, options &amp; correct answer
   • You can optionally add an extra explanation

━━━━━━━━━━━━━━━━━━━━━
<b>📚 Multiple Quiz Sets:</b>
You can create as many quiz sets as you want.
When you type /startquiz in a group, the bot shows
all your sets as buttons — tap one to start it.

<b>⏱ Timer:</b> 10–120s per question, set when creating
<b>🔴 First tap</b> on poll option counts — no changes
<b>🏆 Top 15</b> leaderboard shown at end of every quiz"""


# ══════════════════════════════════════════════════════════════
#  /start  and menu callbacks
# ══════════════════════════════════════════════════════════════
@router.message(CommandStart())
async def cmd_start(msg: Message):
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🆕 Create New Quiz Set", callback_data="m:new")],
        [InlineKeyboardButton(text="📋 My Quiz Sets",        callback_data="m:list")],
        [InlineKeyboardButton(text="➕ Add Questions",        callback_data="m:addq")],
        [InlineKeyboardButton(text="❓ Help",                  callback_data="m:help")],
    ])
    await msg.reply(
        f"👋 Hello <b>{msg.from_user.first_name}</b>!\n\n"
        "I run interactive quiz polls in Telegram groups.\n\n"
        "✅ Create <b>multiple quiz sets</b>\n"
        "✅ Add questions manually or by forwarding a poll\n"
        "✅ Attach photos to questions\n"
        "✅ Pick which set to run each time\n"
        "✅ Top-15 leaderboard after every quiz",
        reply_markup=kb
    )

@router.callback_query(F.data == "m:new")
async def m_new(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    if cb.message.chat.type != "private":
        await cb.message.reply("📩 Please use /newquiz in my DM."); return
    await _newquiz(cb.message, state, cb.from_user.id)

@router.callback_query(F.data == "m:list")
async def m_list(cb: CallbackQuery):
    await cb.answer()
    await _myquizzes(cb.message, cb.from_user.id)

@router.callback_query(F.data == "m:addq")
async def m_addq_cb(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    if cb.message.chat.type != "private":
        await cb.message.reply("📩 Please use /addq in my DM."); return
    await _start_addq(cb.message, state, cb.from_user.id)

@router.callback_query(F.data == "m:help")
async def m_help(cb: CallbackQuery):
    await cb.answer()
    await cb.message.reply(HELP)

@router.message(Command("help"))
async def cmd_help(msg: Message): await msg.reply(HELP)

@router.message(Command("cancel"))
async def cmd_cancel(msg: Message, state: FSMContext):
    if await state.get_state():
        await state.clear()
        await msg.reply("❌ Cancelled.", reply_markup=ReplyKeyboardRemove())
    else:
        await msg.reply("Nothing to cancel.")


# ══════════════════════════════════════════════════════════════
#  CREATE QUIZ  →  title → description → timer
# ══════════════════════════════════════════════════════════════
async def _newquiz(msg, state, uid):
    if not dm_allowed(uid): await msg.reply("⛔ Not authorized."); return
    await state.clear()
    await state.set_state(CQ.title)
    await msg.reply(
        "🆕 <b>Create New Quiz Set</b>\n\n"
        "<b>Step 1/3</b> — Send the <b>title</b> for this quiz set:\n"
        "<i>e.g. Science Quiz, GK Round 1, History Set 2…</i>\n\n"
        "/cancel to abort."
    )

@router.message(Command("newquiz"))
async def cmd_newquiz(msg: Message, state: FSMContext):
    if msg.chat.type != "private": await msg.reply("📩 Use /newquiz in my DM."); return
    await _newquiz(msg, state, msg.from_user.id)

@router.message(CQ.title)
async def cq_title(msg: Message, state: FSMContext):
    if msg.text and msg.text.startswith("/"): return
    t = msg.text.strip()
    if len(t) < 2: await msg.reply("❌ Title too short. Try again:"); return
    await state.update_data(title=t)
    await state.set_state(CQ.description)
    await msg.reply(
        f"✅ Title: <b>{t}</b>\n\n"
        "<b>Step 2/3</b> — Send a short <b>description</b>, or /skip:"
    )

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
    await state.set_state(CQ.timer)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="⚡10s",  callback_data="timer:10"),
            InlineKeyboardButton(text="15s",    callback_data="timer:15"),
            InlineKeyboardButton(text="20s",    callback_data="timer:20"),
            InlineKeyboardButton(text="30s",    callback_data="timer:30"),
        ],
        [
            InlineKeyboardButton(text="45s",    callback_data="timer:45"),
            InlineKeyboardButton(text="60s",    callback_data="timer:60"),
            InlineKeyboardButton(text="90s",    callback_data="timer:90"),
            InlineKeyboardButton(text="🐢120s", callback_data="timer:120"),
        ],
    ])
    await msg.reply(
        "<b>Step 3/3</b> — Choose the <b>timer per question</b>:\n\n"
        f"Range: <b>{MIN_TIMER}–{MAX_TIMER} seconds</b>\n"
        "Or type a custom value, e.g. <code>25</code>:",
        reply_markup=kb
    )

@router.callback_query(F.data.startswith("timer:"), CQ.timer)
async def cq_timer_btn(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await _finish_create_quiz(cb.message, state, cb.from_user.id, int(cb.data.split(":")[1]))

@router.message(CQ.timer)
async def cq_timer_text(msg: Message, state: FSMContext):
    if msg.text and msg.text.startswith("/"): return
    try:
        t = int(msg.text.strip())
    except ValueError:
        await msg.reply(f"❌ Enter a number between {MIN_TIMER}–{MAX_TIMER}.")
        return
    if not (MIN_TIMER <= t <= MAX_TIMER):
        await msg.reply(f"❌ Must be {MIN_TIMER}–{MAX_TIMER} seconds.")
        return
    await _finish_create_quiz(msg, state, msg.from_user.id, t)

async def _finish_create_quiz(msg, state, uid, timer):
    data = await state.get_data()
    await state.clear()
    qid = await db.create_quiz(uid, data["title"], data.get("description"), timer)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Add Questions Now", callback_data=f"addq:{qid}")],
        [InlineKeyboardButton(text="📋 My Quiz Sets",       callback_data="m:list")],
    ])
    await msg.reply(
        f"🎉 <b>Quiz Set Created!</b>\n\n"
        f"🆔 ID     : <b>#{qid}</b>\n"
        f"📋 Title  : <b>{data['title']}</b>\n"
        f"⏱ Timer  : <b>{timer}s</b> per question\n\n"
        "Now add questions:",
        reply_markup=kb
    )


# ══════════════════════════════════════════════════════════════
#  LIST / DELETE QUIZ SETS
# ══════════════════════════════════════════════════════════════
async def _myquizzes(msg, uid):
    qs = await db.get_user_quizzes(uid)
    if not qs:
        await msg.reply("📭 No quiz sets yet.\nCreate one with /newquiz")
        return
    lines = [f"📚 <b>Your Quiz Sets ({len(qs)} total):</b>\n"]
    for q in qs:
        cnt = await db.count_questions(q["id"])
        lines.append(
            f"<b>#{q['id']}</b>  {q['title']}  ⏱{q.get('timer', DEFAULT_TIMER)}s\n"
            f"   📝 {cnt} question(s)"
            + (f"  │  <i>{q['description']}</i>" if q.get("description") else "")
        )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Add Questions", callback_data="m:addq")],
        [InlineKeyboardButton(text="🆕 New Quiz Set",  callback_data="m:new")],
    ])
    await msg.reply("\n\n".join(lines), reply_markup=kb)

@router.message(Command("myquizzes"))
async def cmd_myquizzes(msg: Message):
    await _myquizzes(msg, msg.from_user.id)

@router.message(Command("deletequiz"))
async def cmd_delquiz(msg: Message):
    if msg.chat.type != "private": await msg.reply("📩 Use in DM."); return
    parts = msg.text.split()
    if len(parts) < 2 or not parts[1].isdigit():
        await msg.reply("Usage: /deletequiz <id>\nGet IDs with /myquizzes")
        return
    ok = await db.delete_quiz(int(parts[1]), msg.from_user.id)
    await msg.reply(
        f"🗑 Quiz set #{parts[1]} deleted." if ok
        else f"❌ Quiz set #{parts[1]} not found or not yours."
    )


# ══════════════════════════════════════════════════════════════
#  ADD QUESTIONS — pick quiz set
# ══════════════════════════════════════════════════════════════
async def _start_addq(msg, state, uid):
    if not dm_allowed(uid): await msg.reply("⛔ Not authorized."); return
    qs = await db.get_user_quizzes(uid)
    if not qs:
        await msg.reply("❌ No quiz sets yet. Create one with /newquiz")
        return
    if len(qs) == 1:
        await _ask_method(msg, state, qs[0]["id"], qs[0]["title"])
        return
    # Multiple quiz sets — show inline picker
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(
            text=f"📋 #{q['id']}  {q['title']}  ⏱{q.get('timer', DEFAULT_TIMER)}s",
            callback_data=f"addq:{q['id']}"
        )]
        for q in qs
    ])
    await msg.reply(
        "📚 <b>Which quiz set do you want to add questions to?</b>",
        reply_markup=kb
    )

@router.message(Command("addq"))
async def cmd_addq(msg: Message, state: FSMContext):
    if msg.chat.type != "private": await msg.reply("📩 Use /addq in my DM."); return
    await _start_addq(msg, state, msg.from_user.id)

@router.callback_query(F.data.startswith("addq:"))
async def cb_addq(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    qid = int(cb.data.split(":")[1])
    q = await db.get_quiz(qid)
    if not q: await cb.message.reply("❌ Quiz set not found."); return
    if q["owner_id"] != cb.from_user.id:
        await cb.message.reply("⛔ Not your quiz."); return
    await _ask_method(cb.message, state, qid, q["title"])


# ══════════════════════════════════════════════════════════════
#  ADD QUESTIONS — pick method
# ══════════════════════════════════════════════════════════════
async def _ask_method(msg, state, quiz_id, quiz_title):
    await state.set_state(AQ.method)
    await state.update_data(quiz_id=quiz_id, quiz_title=quiz_title)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✏️ Manual  (type question + options)", callback_data="method:manual")],
        [InlineKeyboardButton(text="📨 Forward a Telegram Quiz Poll",       callback_data="method:forward")],
    ])
    await msg.reply(
        f"➕ <b>Adding to: {quiz_title}</b>\n\n"
        "How do you want to add the question?",
        reply_markup=kb
    )

# ── Method: Forward a poll ──
@router.callback_query(F.data == "method:forward", AQ.method)
async def method_forward(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.set_state(AQ.awaiting_poll)
    await cb.message.reply(
        "📨 <b>Forward a Telegram Quiz Poll here.</b>\n\n"
        "The bot will auto-read:\n"
        "• Question text\n"
        "• All options\n"
        "• Correct answer\n"
        "• Explanation (if any)\n\n"
        "<i>Only quiz-type polls work (not regular polls).</i>\n\n"
        "/cancel to abort."
    )

@router.message(AQ.awaiting_poll)
async def recv_forwarded_poll(msg: Message, state: FSMContext):
    if msg.text and msg.text.startswith("/"): return

    poll = msg.poll
    if not poll:
        await msg.reply(
            "❌ No poll found in this message.\n"
            "Please <b>forward</b> a Telegram quiz poll.\n/cancel to abort."
        )
        return
    if poll.type != "quiz":
        await msg.reply(
            "❌ This is a regular poll, not a quiz poll.\n"
            "Only quiz-type polls (with a correct answer marked) work.\n/cancel to abort."
        )
        return

    data       = await state.get_data()
    options    = [o.text for o in poll.options]
    answer_idx = poll.correct_option_id
    explanation = poll.explanation or None

    qid = await db.add_question(
        data["quiz_id"], poll.question, options, answer_idx, explanation, photo_id=None
    )
    cnt = await db.count_questions(data["quiz_id"])
    await state.clear()

    opts_text = "\n".join(
        f"{'✅' if i == answer_idx else '▪️'} {chr(65+i)}. {o}"
        for i, o in enumerate(options)
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📨 Forward Another Poll",  callback_data=f"addq:{data['quiz_id']}")],
        [InlineKeyboardButton(text="✏️ Add Manual Question",   callback_data=f"addq:{data['quiz_id']}")],
        [InlineKeyboardButton(text="✅ Done",                   callback_data="done")],
    ])
    await msg.reply(
        f"🎉 <b>Question #{qid} imported from poll!</b>\n\n"
        f"❓ {poll.question}\n\n{opts_text}\n\n"
        f"{'📖 ' + explanation if explanation else ''}\n\n"
        f"📊 Quiz set now has <b>{cnt}</b> question(s).",
        reply_markup=kb
    )

# ── Method: Manual ──
@router.callback_query(F.data == "method:manual", AQ.method)
async def method_manual(cb: CallbackQuery, state: FSMContext):
    await cb.answer()
    await state.set_state(AQ.photo)
    await cb.message.reply(
        "🖼 <b>Step 1/5 — Photo (optional)</b>\n\n"
        "Send a <b>photo</b> for this question, or /skip for text-only.\n\n"
        "<i>The photo is shown to participants before the poll appears.</i>"
    )

@router.message(Command("skip"), AQ.photo)
async def aq_skip_photo(msg: Message, state: FSMContext):
    await state.update_data(photo_id=None)
    await state.set_state(AQ.question)
    await msg.reply(
        "✅ No photo.\n\n"
        "📝 <b>Step 2/5 — Send the question text:</b>\n"
        "<i>Max 300 characters.</i>"
    )

@router.message(AQ.photo, F.photo)
async def aq_photo(msg: Message, state: FSMContext):
    photo_id = msg.photo[-1].file_id   # largest resolution
    await state.update_data(photo_id=photo_id)
    await state.set_state(AQ.question)
    await msg.reply(
        "✅ Photo saved!\n\n"
        "📝 <b>Step 2/5 — Send the question text:</b>\n"
        "<i>Max 300 characters.</i>"
    )

@router.message(AQ.photo)
async def aq_photo_wrong(msg: Message, state: FSMContext):
    if msg.text and msg.text.startswith("/"): return
    await msg.reply("❌ Please send a <b>photo</b>, or /skip to continue without one.")

@router.message(AQ.question)
async def aq_q(msg: Message, state: FSMContext):
    if msg.text and msg.text.startswith("/"): return
    t = msg.text.strip()
    if len(t) < 3: await msg.reply("❌ Too short. Try again:"); return
    if len(t) > 300: await msg.reply("❌ Max 300 characters (Telegram poll limit)."); return
    await state.update_data(question=t)
    await state.set_state(AQ.options)
    await msg.reply(
        "✅ Question saved!\n\n"
        "📝 <b>Step 3/5 — Send answer options</b>, one per line (2–4):\n\n"
        "<i>Example:\nParis\nLondon\nBerlin\nMadrid</i>"
    )

@router.message(AQ.options)
async def aq_opts(msg: Message, state: FSMContext):
    if msg.text and msg.text.startswith("/"): return
    opts = [l.strip() for l in msg.text.strip().splitlines() if l.strip()]
    if len(opts) < 2: await msg.reply("❌ Need at least 2 options."); return
    opts = opts[:4]
    for o in opts:
        if len(o) > 100:
            await msg.reply(f"❌ Option too long (max 100 chars):\n{o[:60]}...")
            return
    await state.update_data(options=opts)
    await state.set_state(AQ.answer)
    kb = ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=f"{chr(65+i)}. {o}")] for i, o in enumerate(opts)],
        resize_keyboard=True, one_time_keyboard=True
    )
    await msg.reply("✅ Options saved!\n\n🎯 <b>Step 4/5 — Pick the correct answer:</b>", reply_markup=kb)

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
        await msg.reply(f"❌ Invalid. Choose A–{chr(64+len(opts))}.", reply_markup=ReplyKeyboardRemove())
        return
    await state.update_data(answer_idx=ai)
    await state.set_state(AQ.explanation)
    await msg.reply(
        f"✅ Correct answer: <b>{chr(65+ai)}. {opts[ai]}</b>\n\n"
        "📖 <b>Step 5/5 — Send an explanation</b> (shown after poll closes), or /skip:",
        reply_markup=ReplyKeyboardRemove()
    )

@router.message(Command("skip"), AQ.explanation)
async def aq_skip_expl(msg: Message, state: FSMContext):
    await _save_q(msg, state, None)

@router.message(AQ.explanation)
async def aq_expl(msg: Message, state: FSMContext):
    if msg.text and msg.text.startswith("/"): return
    await _save_q(msg, state, msg.text.strip()[:200])

async def _save_q(msg, state, expl):
    data = await state.get_data()
    await state.clear()
    photo_id = data.get("photo_id")
    try:
        qid = await db.add_question(
            data["quiz_id"], data["question"], data["options"],
            data["answer_idx"], expl, photo_id
        )
        cnt = await db.count_questions(data["quiz_id"])
        opts_text = "\n".join(
            f"{'✅' if i == data['answer_idx'] else '▪️'} {chr(65+i)}. {o}"
            for i, o in enumerate(data["options"])
        )
        photo_note = "🖼 Has photo attached\n" if photo_id else ""
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="➕ Add Another Question", callback_data=f"addq:{data['quiz_id']}")],
            [InlineKeyboardButton(text="✅ Done",                  callback_data="done")],
        ])
        await msg.reply(
            f"🎉 <b>Question #{qid} Saved!</b>\n\n"
            f"{photo_note}"
            f"❓ {data['question']}\n\n{opts_text}\n\n"
            f"{'📖 ' + expl if expl else ''}\n\n"
            f"📊 Quiz set now has <b>{cnt}</b> question(s).",
            reply_markup=kb
        )
    except Exception as e:
        logger.error(e); await msg.reply("❌ Error saving. Try again.")

@router.callback_query(F.data == "done")
async def cb_done(cb: CallbackQuery):
    await cb.answer("✅ Done!")
    await cb.message.reply(
        "✅ <b>All done!</b>\n\n"
        "Run your quiz in any group with /startquiz\n"
        "View all quiz sets with /myquizzes"
    )


# ══════════════════════════════════════════════════════════════
#  START QUIZ IN GROUP
# ══════════════════════════════════════════════════════════════
@router.message(Command("startquiz"))
async def cmd_startquiz(msg: Message, bot: Bot):
    if msg.chat.type == "private":
        await msg.reply("❌ Use /startquiz in a group or channel."); return
    if not await is_admin(bot, msg.chat.id, msg.from_user.id):
        await msg.reply("⛔ Only group admins can start a quiz."); return

    tid = thread_id(msg)
    if qm.is_active(msg.chat.id, tid):
        await msg.reply("⚠️ A quiz is already running here!\nUse /stopquiz to end it first."); return

    qs    = await db.get_user_quizzes(msg.from_user.id)
    valid = []
    for q in qs:
        cnt = await db.count_questions(q["id"])
        if cnt > 0: valid.append((q, cnt))

    if not valid:
        await msg.reply(
            "❌ You have no quiz sets with questions!\n\n"
            "📩 Go to my DM:\n"
            "1. /newquiz — create a set\n"
            "2. /addq — add questions"
        ); return

    if len(valid) == 1:
        await _launch(msg, valid[0][0], valid[0][1], tid); return

    # ── Multiple sets — show inline picker ──
    rows = []
    for i, (q, c) in enumerate(valid):
        label = f"⭐ #{q['id']}  {q['title']}  ({c} Qs │ ⏱{q.get('timer', DEFAULT_TIMER)}s)"
        rows.append([InlineKeyboardButton(text=label, callback_data=f"sq:{q['id']}:{msg.from_user.id}")])

    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    await msg.reply(
        f"📚 <b>You have {len(valid)} quiz sets available.</b>\n\n"
        "Tap one to start it here:",
        reply_markup=kb
    )

@router.callback_query(F.data.startswith("sq:"))
async def cb_sq(cb: CallbackQuery, bot: Bot):
    parts = cb.data.split(":")
    qid   = int(parts[1])
    uid   = int(parts[2])

    if cb.from_user.id != uid:
        await cb.answer("❌ Only the person who typed /startquiz can pick.", show_alert=True); return
    await cb.answer()

    chat_id = cb.message.chat.id
    tid     = thread_id_cb(cb)

    if qm.is_active(chat_id, tid):
        await cb.message.reply("⚠️ A quiz is already running here!"); return

    q = await db.get_quiz(qid)
    if not q: await cb.message.reply("❌ Quiz set not found."); return
    cnt = await db.count_questions(qid)
    if cnt == 0: await cb.message.reply("❌ This quiz set has no questions!"); return

    await _launch(cb.message, q, cnt, tid)

async def _launch(msg, quiz, cnt, tid):
    qs    = await db.get_questions(quiz["id"])
    qids  = [q["id"] for q in qs]
    timer = quiz.get("timer", DEFAULT_TIMER)
    loc   = f"topic #{tid}" if tid else "this group"
    photo_count = sum(1 for q in qs if q.get("photo_id"))
    photo_note  = f"\n🖼 Photo questions : <b>{photo_count}</b>" if photo_count else ""

    skw = dict(
        chat_id=msg.chat.id,
        text=(
            f"🚀 <b>QUIZ STARTING!</b>\n\n"
            f"📋 <b>{quiz['title']}</b>\n"
            + (f"📝 {quiz['description']}\n" if quiz.get("description") else "") +
            f"\n❓ Questions  : <b>{cnt}</b>{photo_note}\n"
            f"⏱ Timer      : <b>{timer}s</b> per question\n"
            f"📍 Scope      : <b>{loc}</b>\n"
            f"🔴 First tap counts — no changing answers!\n"
            f"🏆 Top 15 shown at the end\n\n"
            "Get ready… 🎯"
        )
    )
    if tid: skw["message_thread_id"] = tid
    await msg.bot.send_message(**skw)
    await qm.start(quiz["id"], msg.chat.id, tid, msg.from_user.id, qids, timer)


# ══════════════════════════════════════════════════════════════
#  STOP QUIZ
# ══════════════════════════════════════════════════════════════
@router.message(Command("stopquiz"))
async def cmd_stopquiz(msg: Message, bot: Bot):
    if msg.chat.type == "private": await msg.reply("❌ Use in a group."); return
    if not await is_admin(bot, msg.chat.id, msg.from_user.id):
        await msg.reply("⛔ Only group admins can stop a quiz."); return
    tid = thread_id(msg)
    ok  = await qm.stop(msg.chat.id, tid)
    await msg.reply("🛑 Quiz stopped. Results shown above." if ok else "ℹ️ No active quiz here.")


# ══════════════════════════════════════════════════════════════
#  POLL ANSWER HANDLER
# ══════════════════════════════════════════════════════════════
@router.poll_answer()
async def on_poll_answer(pa: PollAnswer):
    try:
        await qm.handle_poll_answer(pa)
    except Exception as e:
        logger.error(f"Poll answer err: {e}")


# ══════════════════════════════════════════════════════════════
#  MAIN
# ══════════════════════════════════════════════════════════════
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
