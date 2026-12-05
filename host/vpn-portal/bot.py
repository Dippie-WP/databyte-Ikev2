"""Databyte VPN Admin Bot — Telegram interface for the VPN portal.

Lives inside the FastAPI app process (no separate service). Whitelist-only:
chat_id 7748884597 (Zun). Commands call internal portal helpers directly.

Commands:
  /start /help
  /status - service health, 24h auth count, live session count
  /stats - bandwidth today/7d/30d from radacct
  /sessions - live VPN sessions
  /customers - all customers
  /customer <id|name> - drill-down
  /create <name> [display] - create customer, return creds (auto-delete 60s)
  /creds <id|name|eap-identity> - fetch current creds from rw-eap.conf (auto-delete 60s)
  /disable <id|name> - set is_active=0
  /enable <id|name> - set is_active=1
  /freeze <id|name> [30m|2h|7d] - TEMP suspend: deny new tunnels, auto-lifts
  /unfreeze <id|name> - lift a freeze (credentials untouched)
  /disconnect <name> - CoA kick via radclient 127.0.0.1:3779
  /logs <name> [n=20] - last N radpostauth entries
"""
import logging
import os
import re
import subprocess
import threading
from datetime import datetime, timezone

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

import asyncio as _asyncio_MWCH

SITE_FQDN = os.environ.get("SITE_FQDN", "za-jnb-01-vpn.databyte.co.za")


class MultiWorkerConversationHandler(ConversationHandler):
    """PTB v22 ConversationHandler subclass that forces load + write-through
    to the shared persistence backend (bot_persistence.MariaDBPersistence)
    on every webhook call.

    The default ConversationHandler caches state in self._conversations on
    each Application instance. With multi-worker gunicorn (--workers 4),
    each worker has its own Application instance with its own _conversations
    dict, so the cache never sees state written by other workers. This causes
    the 6-step /create ConversationHandler flow to fail across workers.

    Fix:
    - check_update: on cache miss, synchronously load from
      application.persistence.get_conversations(self.name) via
      asyncio.run_coroutine_threadsafe and populate self._conversations.
    - _update_state: write through to application.persistence.update_conversation
      immediately via application.create_task (async write, non-blocking).
    """

    def check_update(self, update: object):
        """Override to force reload from shared persistence on cache miss.

        HOT-253 (applied 2026-09-21 15:07 UTC): sync (drop async/await) because
        PTB 22 Application calls check_update synchronously inside an async
        context (process_update). Use asyncio.run_coroutine_threadsafe against
        the running loop to load state from MariaDB on cache miss. Reordered so
        super().check_update() runs FIRST, stale-state-clear only triggers if
        super returns None (the v2.6.11 FIX-1 block cleared state for EVERY
        /-prefixed update, breaking /create at step 5/6 by killing /skip and
        /back before the OPTIONAL state handler could match them).
        """
        persistence = getattr(self, "persistence_ref", None)
        if (
            isinstance(update, Update)
            and getattr(self, "_persistent", False)
            and getattr(self, "_name", None)
            and persistence is not None
        ):
            try:
                key = self._get_key(update)
            except Exception:
                return None
            if key is not None and key not in self._conversations:
                try:
                    loop = _asyncio_MWCH.get_event_loop()
                    fut = _asyncio_MWCH.run_coroutine_threadsafe(
                        persistence.get_conversations(self._name),
                        loop,
                    )
                    conversations = fut.result(timeout=1.0)
                    if isinstance(conversations, dict) and key in conversations:
                        self._conversations[key] = conversations[key]
                except Exception:
                    pass
        # HOT-253 (corrected): only clear stale ConvH state if super() does NOT
        # match this update. The v2.6.11 version cleared state for EVERY
        # /-prefixed message, including /skip, /back, /cancel which the
        # OPTIONAL state expects to handle -- that broke the /create flow at
        # step 5/6. Strip is a no-op if no match.
        _super_result = super().check_update(update)
        if (
            _super_result is None
            and update.message
            and update.message.text
            and update.message.text.startswith('/')
        ):
            try:
                _stale_key = self._get_key(update)
                if _stale_key is not None and _stale_key in self._conversations:
                    self._conversations.pop(_stale_key, None)
                    if persistence is not None:
                        try:
                            _sl = _asyncio_MWCH.get_event_loop()
                            _sf = _asyncio_MWCH.run_coroutine_threadsafe(
                                persistence.update_conversation(self._name, _stale_key, None),
                                _sl,
                            )
                            _sf.result(timeout=1.0)
                        except Exception:
                            pass
            except Exception:
                pass
        return _super_result

    async def handle_update(self, update, application, check_result, context):
        """Override to write through to shared persistence immediately.

        Default PTB 22 only calls application.persistence.update_* from the
        generic update_persistence path, which the ConversationHandler does NOT
        override to flush self._conversations. So conversation state would be
        lost across workers on application restart or cache eviction.
        Here we explicitly flush to persistence right after the handler returns.
        """
        # NOTE: PTB 22 Application.process_update does NOT await async
        # check_update results before passing them to handle_update. To work around this,
        # the proper fix is in the caller (app.py webhook handler) which must manually
        # iterate handlers and await check_update results itself, instead of relying on
        # bot_app.process_update() which has this bug. With that caller-side fix,
        # check_result will always be a resolved value here.
        # NOTE: v2.6.11 fix: caller (app.py webhook handler) is responsible for
        # awaiting any coroutine from handler.check_update() before passing to
        # handler.handle_update(). PTB 22 Application.process_update does NOT await
        # async check_update results itself. So check_result may arrive as a coroutine
        # OR as a resolved value (depending on whether the caller awaited it). This
        # handler handles both cases safely:
        #   - None (no ConversationHandler matched) → return None
        #   - coroutine → await it to get the resolved value
        #   - resolved value (tuple/bool) → pass through as-is
        if check_result is None:
            return None
        if _asyncio_MWCH.iscoroutine(check_result):
            check_result = await check_result
        new_state = await super().handle_update(update, application, check_result, context)
        persistence = getattr(self, "persistence_ref", None)
        if (
            new_state is not None
            and getattr(self, "_persistent", False)
            and getattr(self, "_name", None)
            and persistence is not None
        ):
            try:
                key = self._conversation_key(context)
                if key is not None:
                    # Persist synchronously so the next webhook call from any
                    # worker sees the fresh state via check_update reload.
                    loop = _asyncio_MWCH.get_event_loop()
                    fut = _asyncio_MWCH.run_coroutine_threadsafe(
                        persistence.update_conversation(self._name, key, new_state),
                        loop,
                    )
                    fut.result(timeout=1.0)
            except Exception:
                pass
        return new_state

    async def update_persistence(self, context):
        """v2.6.5 fix: reload conversations from shared persistence BEFORE save.

        PTB's default update_persistence only WRITES self._conversations to the
        persistence backend — it does NOT read from persistence on every webhook call.
        In multi-worker gunicorn, each worker has its own Application instance with its
        own self._conversations cache. By reloading from the shared MariaDB backend
        here, every webhook call sees the latest state across all workers.

        See github.com/python-telegram-bot/python-telegram-bot/issues/5225.
        """
        persistence = getattr(self, "persistence_ref", None)
        if (
            getattr(self, "_persistent", False)
            and getattr(self, "_name", None)
            and persistence is not None
        ):
            try:
                stored = await persistence.get_conversations(self._name)
                if isinstance(stored, dict):
                    # Refresh local cache from shared backend
                    self._conversations.update(stored)
            except Exception:
                pass
        await super().update_persistence(context)

# Secrets loaded from file (chmod 600, owner vpn-portal:vpn-portal).
# Never logged, never echoed to chat.
TELEGRAM_TOKEN = open("/etc/databyte-vpn-bot/telegram_token").read().strip()
WEBHOOK_SECRET = open("/etc/databyte-vpn-bot/webhook_secret").read().strip()

AUDIT_LOG = "/var/log/vpn-portal/bot-audit.log"
ALLOWED_CHAT_ID = 7748884597  # Zun
RW_EAP_CONF = os.environ.get(
    "RW_EAP_CONF",
    "/opt/strongswan-vpn-gateway/docker/swanctl/conf.d/rw-eap.conf",
)

# Feature flag: block user for N seconds after Disconnect-Request. Layered
# block via two independent mechanisms (so either alone would defeat Android's
# auto-reconnect, both together is bulletproof):
#   1. INSERT radcheck row (username, 'Auth-Type', ':=', 'Reject') — checked
#      BEFORE password attrs in FreeRADIUS authorize section, so Access-Reject
#      is immediate regardless of stored credentials.
#   2. iptables -I INPUT -s <calling_station_id> -p udp --dport 500,4500 -j
#      DROP — Android client can't even reach charon to retry EAP.
# Both layers revert via threading.Timer after block_seconds.
# Set DISCONNECT_BLOCK_SECONDS=N (e.g. 300 = 5 min) on prod to enable.
# Default 0 = disabled (preserves existing behavior).
DISCONNECT_BLOCK_SECONDS = int(os.environ.get("DISCONNECT_BLOCK_SECONDS", "0"))

logger = logging.getLogger("vpn-bot")


def audit(action: str, **details):
    """Append-only audit log. No secrets."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    parts = " ".join(f"{k}={v}" for k, v in details.items())
    line = f"{ts} chat_id={ALLOWED_CHAT_ID} action={action} {parts}\n"
    try:
        with open(AUDIT_LOG, "a") as f:
            f.write(line)
    except Exception as e:
        logger.error(f"audit log write failed: {e}")


def _block_user(eap_identity: str, source_ip: str, block_seconds: int) -> None:
    """Block user via two independent layers for N seconds.

    Option 2 (TKT-030): direct pymysql + iptables subprocess with check=True.
    Replaces the earlier SQLAlchemy _db()/app.db_exec path which had a
    connection-pool visibility bug on the LXC 909 dry run (INSERT was
    committed inside the worker process but invisible to other mariadb
    sessions). Direct pymysql.connect() bypasses the pool entirely.

    Layer 1 (RADIUS): INSERT radcheck row (username, 'Auth-Type', ':=', 'Reject').
    FreeRADIUS checks Auth-Type BEFORE password attrs in the authorize
    section, so Access-Reject is immediate regardless of stored creds.

    Layer 2 (network): iptables -I INPUT -s <source_ip> -p udp --dport
    500,4500 -j DROP. Android client can't even reach charon to retry EAP.
    Uses check=True so iptables errors surface (previously silently failed).

    Either layer alone blocks reconnection; both is bulletproof.
    Both revert via a single threading.Timer after block_seconds.

    Failures in either layer are logged and don't propagate. The
    disconnect itself already succeeded; only the block might not apply.
    """
    # Parse DB_URL for direct pymysql connection (pattern from rotate_eap_credentials)
    db_url = os.environ.get("DB_URL", "")
    # Expected: mysql+pymysql://user:password@host:port/database
    db_user = db_pass = db_host = db_port = db_name = ""
    try:
        from urllib.parse import urlparse
        parsed = urlparse(db_url)
        db_user = parsed.username or ""
        db_pass = parsed.password or ""
        db_host = parsed.hostname or "127.0.0.1"
        db_port = str(parsed.port or 3306)
        db_name = (parsed.path or "/radius").lstrip("/") or "radius"
    except Exception:
        pass

    try:
        import pymysql
        conn = pymysql.connect(
            host=db_host, port=int(db_port),
            user=db_user, password=db_pass,
            database=db_name, connect_timeout=5,
            autocommit=True,  # critical: write is immediately visible
        )
        try:
            with conn.cursor() as cur:
                # Layer 1: FreeRADIUS Auth-Type=Reject
                # Uses ? placeholders (pymysql native)
                cur.execute(
                    "INSERT INTO radcheck (username, attribute, op, value) "
                    "VALUES (%s, %s, %s, %s) "
                    "ON DUPLICATE KEY UPDATE value=%s",
                    (eap_identity, "Auth-Type", ":=", "Reject", "Reject"),
                )
                # Record the block as a lock, so unfreeze can tell a 60s block
                # apart from a long freeze on the same identity.
                cur.execute(
                    "INSERT INTO identity_locks (username, kind, until_dt, actor) "
                    "VALUES (%s, 'block', DATE_ADD(UTC_TIMESTAMP(), INTERVAL %s SECOND), 'bot:disconnect') "
                    "ON DUPLICATE KEY UPDATE until_dt=VALUES(until_dt)",
                    (eap_identity, int(block_seconds)),
                )
        finally:
            conn.close()

        # Layer 2: iptables DROP for source IP (block at network layer).
        # Uses -I (insert at top) so the rule is evaluated first. Uses
        # check=True so iptables errors surface instead of silently failing.
        if source_ip:
            try:
                subprocess.run(
                    [
                        "iptables", "-I", "INPUT",
                        "-s", source_ip,
                        "-p", "udp", "-m", "multiport", "--dports", "500,4500",
                        "-j", "DROP",
                    ],
                    capture_output=True, text=True, timeout=5,
                    check=True,
                )
            except subprocess.CalledProcessError as ipt_err:
                logger.warning(
                    f"_block_user: iptables DROP failed for "
                    f"{eap_identity}/{source_ip}: {ipt_err.stderr}"
                )
            except Exception as ipt_err:
                logger.warning(
                    f"_block_user: iptables DROP error for "
                    f"{eap_identity}/{source_ip}: {ipt_err}"
                )

        # Schedule revert (one Timer, reverts both layers atomically)
        threading.Timer(
            block_seconds,
            _unblock_user,
            args=(eap_identity, source_ip),
        ).start()
        audit(
            "disconnect_block",
            eap_identity=eap_identity,
            block_seconds=block_seconds,
            source_ip=source_ip or "none",
        )
        logger.info(
            f"_block_user: {eap_identity} blocked for {block_seconds}s"
            f"{f' (src IP {source_ip})' if source_ip else ''}"
        )
    except Exception as e:
        logger.warning(f"_block_user: failed to block {eap_identity}: {e}")


def _unblock_user(eap_identity: str, source_ip: str) -> None:
    """Revert the block: DELETE Auth-Type=Reject row + remove iptables DROP rule.

    Option 2 (TKT-030): direct pymysql + iptables subprocess with check=True.
    Mirrors _block_user's Option 2 pattern. Idempotent: each operation
    matches what _block_user created, so a partial-block revert is safe.

    Runs on a daemon thread via threading.Timer (one per block, started
    inside _block_user).
    """
    db_url = os.environ.get("DB_URL", "")
    db_user = db_pass = db_host = db_port = db_name = ""
    try:
        from urllib.parse import urlparse
        parsed = urlparse(db_url)
        db_user = parsed.username or ""
        db_pass = parsed.password or ""
        db_host = parsed.hostname or "127.0.0.1"
        db_port = str(parsed.port or 3306)
        db_name = (parsed.path or "/radius").lstrip("/") or "radius"
    except Exception:
        pass

    try:
        import pymysql
        conn = pymysql.connect(
            host=db_host, port=int(db_port),
            user=db_user, password=db_pass,
            database=db_name, connect_timeout=5,
            autocommit=True,
        )
        try:
            with conn.cursor() as cur:
                # Layer 1 revert: drop THIS block's lock, then remove the
                # Auth-Type=Reject row only if no lock of any kind is left --
                # otherwise a 60s block would silently cancel a long freeze.
                cur.execute(
                    "DELETE FROM identity_locks WHERE username = %s AND kind = 'block'",
                    (eap_identity,),
                )
                cur.execute(
                    "SELECT 1 FROM identity_locks WHERE username = %s LIMIT 1",
                    (eap_identity,),
                )
                if cur.fetchone() is None:
                    cur.execute(
                        "DELETE FROM radcheck "
                        "WHERE username = %s AND attribute = %s AND value = %s",
                        (eap_identity, "Auth-Type", "Reject"),
                    )
                else:
                    logger.info(
                        "_unblock_user: keeping Auth-Type=Reject for %s (another lock remains)",
                        eap_identity,
                    )
        finally:
            conn.close()

        # Layer 2 revert: remove iptables DROP rule
        if source_ip:
            try:
                subprocess.run(
                    [
                        "iptables", "-D", "INPUT",
                        "-s", source_ip,
                        "-p", "udp", "-m", "multiport", "--dports", "500,4500",
                        "-j", "DROP",
                    ],
                    capture_output=True, text=True, timeout=5,
                    check=True,
                )
            except subprocess.CalledProcessError as ipt_err:
                logger.warning(
                    f"_unblock_user: iptables -D failed for "
                    f"{eap_identity}/{source_ip}: {ipt_err.stderr}"
                )
            except Exception as ipt_err:
                logger.warning(
                    f"_unblock_user: iptables -D error for "
                    f"{eap_identity}/{source_ip}: {ipt_err}"
                )

        audit(
            "disconnect_unblock",
            eap_identity=eap_identity,
            source_ip=source_ip or "none",
        )
        logger.info(f"_unblock_user: {eap_identity} unblocked")
    except Exception as e:
        logger.error(f"_unblock_user: FAILED for {eap_identity}: {e}")

def _startup_recover_orphaned_blocks() -> None:
    """Clean up any orphaned Auth-Type=Reject rows left by a crashed bot.

    Called once at build_application() startup. In steady state, no
    Auth-Type=Reject rows should exist — they're removed by _unblock_user
    Timer after block_seconds. If any are found, they belong to a previous
    bot session that crashed mid-block — delete them so the user can auth.

    iptables rules are kernel-state and survive bot restart, so they
    are not cleaned here. (iptables rules inserted via iptables -I are
    lost on reboot anyway.)
    """
    try:
        import app
        # Only clear rows that belong to NO lock: a legit freeze must survive a
        # bot restart. (The old code deleted EVERY Reject row at startup, which
        # would have silently lifted any long freeze.)
        rows = app.db_query(
            "SELECT r.username FROM radcheck r "
            "WHERE r.attribute = 'Auth-Type' AND r.value = 'Reject' "
            "AND NOT EXISTS (SELECT 1 FROM identity_locks l WHERE l.username = r.username)",
            (),
        )
        for row in rows:
            username = row["username"]
            app.db_exec(
                "DELETE FROM radcheck "
                "WHERE username = ? AND attribute = 'Auth-Type' "
                "AND value = 'Reject'",
                (username,),
            )
            audit(
                "disconnect_block_orphan_recovered",
                eap_identity=username,
            )
            logger.warning(
                f"startup_recover_orphaned_blocks: restored {username}"
            )
    except Exception as e:
        logger.error(
            f"startup_recover_orphaned_blocks: query failed: {e}"
        )



async def reject_non_admin(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Silently reject anything from non-whitelisted chat_ids."""
    chat = update.effective_chat
    if chat and chat.id != ALLOWED_CHAT_ID:
        u = update.effective_user
        uname = u.username if u else None
        logger.warning(f"REJECT chat_id={chat.id} user={uname}")


async def _auto_delete_job(context: ContextTypes.DEFAULT_TYPE):
    job = context.job
    try:
        await context.bot.delete_message(chat_id=job.chat_id, message_id=job.data)
    except Exception as e:
        logger.warning(f"auto-delete failed msg={job.data}: {e}")


def schedule_delete(context, chat_id: int, message_id: int, delay: int = 60):
    """Schedule auto-delete of a message (default 60s).

    No-op if the Application was built without a JobQueue (job_queue is None).
    The customer creation still succeeds — this just means the success/error
    message won't be auto-deleted after 60s.
    """
    if context.job_queue is None:
        return
    context.job_queue.run_once(
        _auto_delete_job, delay, chat_id=chat_id, data=message_id
    )


def send_credentials_sync(
    *,
    telegram_id: str,
    eap_identity: str,
    password: str,
    tier_display: str = "",
) -> None:
    """Mock: send credentials via Telegram. No-op.

    In production the bot runs in webhook mode (HOT-260); credentials are
    surfaced via:
    - the API return dict that ct_confirm formats into the success message
    - the audit log entry that records the /create action
    - the operator via /api/customers GET

    This function exists as a placeholder that app.create_client / update_customer
    call (5 places in app.py:1513-1569) so those code paths don't AttributeError.
    Real Telegram push happens at user-initiated onboarding, not at bot /create.

    STAGE CODE: CT_CRED_SEND_FAIL -- if this raises, app.py:1513-1569 catches it.
    """
    audit(
        "send_credentials",
        telegram_id=telegram_id,
        eap_identity=eap_identity,
    )
    logger.info(
        "send_credentials_sync called telegram_id=%s eap_identity=%s tier=%s (no-op mock)",
        telegram_id, eap_identity, tier_display,
    )


async def cmd_bake(update, context):
    """/bake <id|name> [device_name] - re-bake the Windows .ps1 installer for a customer.

    Mirrors what /create does at step 6/6 (TKT-BAKE block in ct_confirm), but
    standalone. Reads the existing Cleartext-Password from radcheck, calls
    build_installer.build_installer(mode="hostile"), sends the .ps1 as a
    Telegram document. Logs to audit.

    HOT-244: refuses is_operator=1 customers (hard, no override).
    """
    if not context.args:
        await update.message.reply_text("Usage: /bake <id|name> [device_name]")
        return
    audit("bake", arg=context.args)
    import app

    arg = context.args[0]
    device_filter = context.args[1] if len(context.args) > 1 else None

    # 1. Look up customer
    if arg.isdigit():
        rows = app.db_query("SELECT * FROM customers WHERE id = ?", (int(arg),))
    else:
        rows = app.db_query("SELECT * FROM customers WHERE name = ?", (arg,))
    if not rows:
        await update.message.reply_text(f"No customer `{arg}`.")
        return
    cust = rows[0]
    cust_id = cust["id"]
    cust_name = cust["name"]

    # 2. HOT-244: refuse operator customers
    if cust.get("is_operator"):
        await update.message.reply_text(
            f"❌ REFUSED: customer `Zidaan` is an operator account (is_operator=1). Cannot bake installer for operator."
        )
        return

    # 3. Find device(s)
    if device_filter:
        devices = app.db_query(
            "SELECT * FROM devices WHERE customer_id = ? AND device_name = ?",
            (cust_id, device_filter)
        )
    else:
        devices = app.db_query("SELECT * FROM devices WHERE customer_id = ?", (cust_id,))
    if not devices:
        await update.message.reply_text(f"No devices found for customer `Zidaan`.")
        return
    if len(devices) > 1 and not device_filter:
        device_names = ", ".join(f"`{d['device_name']}`" for d in devices)
        await update.message.reply_text(
            f"Customer `Zidaan` has {len(devices)} devices ({device_names}). Specify which one: `/bake Zidaan <device_name>`"
        )
        return
    device = devices[0]
    dn = device["device_name"]

    # 4. Check device type
    if device.get("device_type") != "Windows":
        await update.message.reply_text(
            f"Device `{dn}` is type `{device.get('device_type')}`, not Windows. /bake is only for Windows customers."
        )
        return

    # 5. Get EAP identity from users table
    user_id = device.get("strongswan_user_id")
    if not user_id:
        await update.message.reply_text(f"Device `{dn}` has no user_id linked.")
        return
    u = app.db_query("SELECT name FROM users WHERE id = ?", (user_id,))
    if not u:
        await update.message.reply_text(f"users row missing for id={user_id}.")
        return
    eap_identity = u[0]["name"]

    # 6. Get EAP password from radcheck (Cleartext-Password)
    rc = app.db_query(
        "SELECT Value FROM radcheck WHERE UserName = ? AND Attribute = ?",
        (eap_identity, "Cleartext-Password")
    )
    if not rc:
        await update.message.reply_text(f"No Cleartext-Password in radcheck for `{eap_identity}`.")
        return
    eap_password = rc[0]["Value"]

    # 7. Bake and send
    try:
        import sys, os
        from io import BytesIO
        from telegram import InputFile
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), 'scripts'))
        from build_installer import build as build_installer_script
        customer_dict = {
            "name": cust_name,
            "display_name": cust.get("display_name") or cust_name,
        }
        device_dict = {
            "device_name": dn,
            "device_type": "Windows",
        }
        bake_result = build_installer_script(
            customer=customer_dict,
            device=device_dict,
            mode="hostile",
            eap_password=eap_password,
        )
        bio = BytesIO(bake_result["content"].encode("utf-8"))
        bio.name = bake_result["filename"]
        await context.bot.send_document(
            chat_id=update.effective_chat.id,
            document=InputFile(bio, filename=bio.name),
            caption=(
                f"Baked Windows installer for `Zidaan` / `{dn}`. "
                f"Type H (manual entry, hostile networks). "
                f"Forward this file to the customer — they save it, "
                f"right-click -> 'Run with PowerShell' (Admin)."
            ),
        )
        audit(
            "bake_windows_installer",
            customer=cust_name,
            device=dn,
            filename=bake_result["filename"],
        )
    except Exception as bake_err:
        logger.exception("cmd_bake failed: %s", bake_err)
        await update.bot.send_message(
            chat_id=update.effective_chat.id,
            text=f"⚠️ Bake FAILED for `Zidaan`: {bake_err}"
        )


# ---------- Commands ----------

async def cmd_start(update, context):
    audit("start")
    logger.info("cmd_start fired for chat_id=%s", update.effective_chat.id)
    await update.message.reply_text(
        "Databyte VPN Admin Bot\n\n"
        "/help - list commands\n"
        "/status - health + activity\n"
        "/stats - bandwidth today/7d/30d\n"
        "/sessions - live VPN sessions\n"
        "/customers - all customers\n"
        "/customer <id|name> - drill-down\n"
        "/create <name> [display] - new customer\n"
        "/creds <id|name|eap-identity> - fetch creds (auto-del 60s)\n"
        "/disable /enable <id|name>\n"
        "/freeze - tap a client to freeze (or /freeze <name> 24h) - /unfreeze\n"
        "/disconnect <name> - CoA kick\n"
        "/logs <name> [n]"
    )


async def cmd_help(update, context):
    audit("help")
    lines = ["*Commands*", ""]
    for name, _h, desc in BOT_COMMANDS:
        lines.append(f"/{name} - {desc}")
    await safe_md_send(update.message, "\n".join(lines))


async def cmd_status(update, context):
    audit("status")
    import app
    health = app.health()
    auth24 = app.db_query(
        "SELECT COUNT(*) AS n FROM radpostauth "
        "WHERE authdate >= NOW() - INTERVAL 1 DAY "
        "AND username NOT LIKE 'zzcanary-%' "
        "AND username NOT LIKE 'zzeap-%' "
        "AND username NOT LIKE 'zzfmt-%' "
        "AND username NOT LIKE 'zzspike%'"
    )
    n24 = auth24[0]["n"] if auth24 else 0
    sessions = app.swanctl_parse_sas()
    live = sum(1 for s in sessions if s.get("state") == "ESTABLISHED")
    text = (
        "*Service Health*\n"
        f"DB: `{health.get('db_ok')}` customers: `{health.get('db_customers')}`\n"
        f"charon: `{health.get('charon_ok')}`\n\n"
        "*Activity*\n"
        f"Auth (24h): `{n24}`\n"
        f"Live sessions: `{live}`"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)


async def cmd_stats(update, context):
    audit("stats")
    import app

    def fmt(b):
        if not b:
            return "0 B"
        b = int(b)
        for unit in ("B", "KB", "MB", "GB", "TB"):
            if b < 1024:
                return f"{b:.1f} {unit}"
            b /= 1024
        return f"{b:.1f} PB"

    def row(interval):
        r = app.db_query(
            "SELECT COALESCE(SUM(acctinputoctets),0) AS inb, "
            "COALESCE(SUM(acctoutputoctets),0) AS outb, COUNT(*) AS n "
            f"FROM radacct WHERE acctstarttime >= NOW() - INTERVAL {interval}"
        )
        return r[0] if r else {"inb": 0, "outb": 0, "n": 0}

    r1, r7, r30 = row("1 DAY"), row("7 DAY"), row("30 DAY")
    text = (
        "*Bandwidth*\n"
        f"Today: {fmt(r1['inb'])} in / {fmt(r1['outb'])} out ({r1['n']} sessions)\n"
        f"7d:    {fmt(r7['inb'])} in / {fmt(r7['outb'])} out ({r7['n']} sessions)\n"
        f"30d:   {fmt(r30['inb'])} in / {fmt(r30['outb'])} out ({r30['n']} sessions)"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)


async def cmd_sessions(update, context):
    audit("sessions")
    import app
    from datetime import datetime, timezone, timedelta

    def fmt_bytes(n):
        n = int(n or 0)
        if n < 1024:
            return f"{n} B"
        if n < 1024**2:
            return f"{n/1024:.1f} KB"
        if n < 1024**3:
            return f"{n/1024**2:.1f} MB"
        return f"{n/1024**3:.2f} GB"

    sessions = app.swanctl_parse_sas()
    lines = ["*Active Sessions*"]
    if not sessions:
        lines.append("_No active sessions._")
    else:
        for s in sessions[:25]:
            rid = s.get("remote_id") or "?"
            rip = s.get("remote_ip") or "?"
            vip = s.get("vip") or "?"
            st = s.get("state") or "?"
            bi = s.get("bytes_in", 0)
            bo = s.get("bytes_out", 0)
            lines.append(
                f"- `{rid}` `{rip}` -> `{vip}` `{st}` (in: {fmt_bytes(bi)} / out: {fmt_bytes(bo)})"
            )
    # Inline keyboard: one [Disconnect] button per session row.
    # callback_data fits 64-byte Telegram limit ("disc:" + EAP identity).
    keyboard = [
        [InlineKeyboardButton(
            f"⛔ {s.get('remote_id') or '?'}",
            callback_data=f"disc:{s.get('remote_id') or '?'}",
        )]
        for s in sessions[:25]
    ]

    # NEW: Last 2 recent (closed) sessions, excluding currently-live users.
    SAST = timezone(timedelta(hours=2))
    live_usernames = [s.get("remote_id") for s in sessions if s.get("remote_id") and s.get("remote_id") != "?"]
    recent = app.recent_sessions(limit=2, exclude_usernames=live_usernames)
    if recent:
        lines.append("")
        lines.append("*Last 2 recent*")
        def fmt_ts(ts):
            if not ts:
                return "?"
            if isinstance(ts, str):
                ts = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
            # AcctStartTime/AcctStopTime are host-local (SAST), not UTC (audit 2026-11-05).
            ts_utc = ts.replace(tzinfo=SAST) if ts.tzinfo is None else ts
            return ts_utc.astimezone(SAST).strftime("%Y-%m-%d %H:%M")
        def fmt_dur(seconds):
            seconds = int(seconds or 0)
            if seconds < 60:
                return f"{seconds}s"
            m, s = divmod(seconds, 60)
            if m < 60:
                return f"{m}m {s}s"
            h, m = divmod(m, 60)
            return f"{h}h {m:02d}m"
        for i, r in enumerate(recent, 1):
            rname = r.get("UserName") or "?"
            rip = r.get("FramedIPAddress") or "?"
            start = r.get("AcctStartTime")
            stop = r.get("AcctStopTime")
            dur = r.get("AcctSessionTime") or 0
            bi = r.get("AcctInputOctets") or 0
            bo = r.get("AcctOutputOctets") or 0
            lines.append(f"{i}. `{rname}` · `{rip}`")
            lines.append(f"   {fmt_ts(start)} → {fmt_ts(stop)} SAST ({fmt_dur(dur)})")
            lines.append(f"   ↓ {fmt_bytes(bi)} / {fmt_bytes(bo)}")
    else:
        lines.append("")
        lines.append("_No history yet._")

    await update.message.reply_text(
        "\n".join(lines),
        parse_mode=ParseMode.MARKDOWN,
        reply_markup=InlineKeyboardMarkup(keyboard) if keyboard else None,
    )


async def cmd_customers(update, context):
    audit("customers")
    import app
    from datetime import datetime, timezone, timedelta
    SAST = timezone(timedelta(hours=2))

    rows = app.db_query(
        "SELECT c.id, c.name, c.display_name, c.is_active, c.created_at, c.last_session_at, "
        "(SELECT MAX(l.until_dt) FROM identity_locks l WHERE l.kind = 'freeze' "
        " AND (l.username = c.name OR l.username LIKE CONCAT(c.name, '-%'))) AS freeze_until "
        "FROM customers c WHERE COALESCE(c.is_operator, 0) = 0 ORDER BY c.id"
    )
    if not rows:
        await update.message.reply_text("No customers.")
        return

    def fmt_created(ts):
        if not ts:
            return "?"
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(SAST).strftime("%Y-%m-%d")

    def fmt_last_session(ts):
        if not ts:
            return "never"
        if isinstance(ts, str):
            ts = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        # last_session_at copies AcctStopTime = host-local (SAST), not UTC (audit 2026-11-05).
        ts_utc = ts.replace(tzinfo=SAST) if ts.tzinfo is None else ts
        return ts_utc.astimezone(SAST).strftime("%Y-%m-%d %H:%M") + " SAST"

    lines = ["*Customers*", ""]
    for c in rows:
        archived = bool(c.get("is_archived"))
        active = bool(c.get("is_active"))
        if archived:
            flag = "Y"  # yellow archived
        elif active:
            flag = "G"  # green active
        else:
            flag = "R"  # red disabled
        name_disp = c.get("display_name") or ""
        fz = c.get("freeze_until")
        fz_tag = f" ❄ frozen to {fz} UTC" if fz else ""
        lines.append(f"[{flag}] `{c['id']}` `{c['name']}` - {_md(name_disp)}{fz_tag}")
        lines.append(f"Created: {fmt_created(c.get('created_at'))} · Last session: {fmt_last_session(c.get('last_session_at'))}")
        lines.append("------")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)


async def cmd_customer(update, context):
    if not context.args:
        await update.message.reply_text("Usage: /customer <id|name>")
        return
    arg = context.args[0]
    audit("customer", arg=arg)
    import app
    if arg.isdigit():
        rows = app.db_query("SELECT * FROM customers WHERE id = ?", (int(arg),))
    else:
        rows = app.db_query("SELECT * FROM customers WHERE name = ?", (arg,))
    if not rows:
        await update.message.reply_text(f"No customer `{arg}`.")
        return
    c = rows[0]
    devs = app.db_query(
        "SELECT id, device_name, device_type, is_active "
        "FROM devices WHERE customer_id = ?",
        (c["id"],),
    )
    dev_lines = []
    for d in devs:
        flag = "G" if d.get("is_active") else "R"
        dev_lines.append(
            f"  [{flag}] `{d['id']}` `{d.get('device_name')}` ({_md(d.get('device_type'))})"
        )
    text = (
        f"*Customer #{c['id']}*\n"
        f"Slug: `{c['name']}`\n"
        f"Display: {_md(c.get('display_name') or '-')}\n"
        f"Active: {bool(c.get('is_active'))} "
        f"Tier: {c.get('tier_id')} Created: {c.get('created_at')}\n"
        f"Devices:\n" + ("\n".join(dev_lines) if dev_lines else "  (none)")
    )
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)


# ---------- /create ConversationHandler (interactive onboarding) ----------
# /create -- 8-step ConversationHandler (interactive onboarding)
#   0 CLIENT_NAME -> 1 DURATION -> 2 CAP -> 3 SPEED -> 4 DEVICE_TYPE
#   -> 5 NOTES -> 6 CONFIRM -> 7 (terminal: send creds + setup URL)
# Refactored 2026-10-15 per Zun msg #44101-#44118.

# ConversationHandler state IDs
CLIENT_NAME, DURATION, CAP, SPEED, DEVICE_TYPE, NOTES, CONFIRM = range(7)

DEVICE_TYPES = ["Android", "iOS", "Windows", "Linux", "Mac"]
SPEED_PLAN_KEYS = ["lite", "standard", "pro"]
SPEED_PLAN_LABELS = {
    "lite":     "Lite 10/10",
    "standard": "Standard 20/20",
    "pro":      "Pro 40/20",
}
DURATIONS = [
    ("1d_trial", "1d trial"),
    ("3d_demo", "3d demo"),
    ("10d",     "10d"),
    ("14d",     "14d"),
    ("21d",     "21d"),
    ("30d",     "30d"),
    ("40d",     "40d"),
]
CAPS = [
    ("10",    "10 GB"),
    ("20",    "20 GB"),
    ("uncap", "No cap · always tracked"),
]


def _kb(rows):
    return InlineKeyboardMarkup(rows)

def _md(value) -> str:
    """Escape legacy-Markdown delimiters in a DYNAMIC value.

    ParseMode.MARKDOWN (legacy) treats * _ backtick [ as entity delimiters,
    with backslash as the escape char. An ODD count of any delimiter inside
    an otherwise literal string makes Telegram reject the WHOLE message
    ("Can't parse entities: can't find end of the entity"), silently
    dropping the entire response.

    Use ONLY on values interpolated OUTSIDE backticks. A value already
    inside a code span is safe and must NOT be escaped -- the backslash
    would render literally inside the code span.
    """
    bs = chr(92)
    s = "" if value is None else str(value)
    s = s.replace(bs, bs + bs)
    for ch in ("*", "_", "`", "["):
        s = s.replace(ch, bs + ch)
    return s


async def safe_md_send(target, text: str, **kwargs):
    """Send text as legacy Markdown, falling back to plain text on BadRequest.

    Layer-2 defence: even if some un-audited dynamic value carries
    unbalanced Markdown delimiters, the operator still receives the
    content instead of the message vanishing into the journal.
    """
    kwargs.pop("parse_mode", None)
    try:
        return await target.reply_text(text, parse_mode=ParseMode.MARKDOWN, **kwargs)
    except Exception as exc:
        logger.warning("Markdown send rejected (%s); retrying as plain text", exc)
        return await target.reply_text(text, **kwargs)


async def _error_handler(update, context):
    """Catch-all so a command NEVER fails silently.

    Without this, PTB logs "No error handlers are registered" and the
    operator sees nothing at all, with no clue which command broke.
    """
    logger.error("Unhandled error in update=%s: %s", update, context.error,
                 exc_info=context.error)
    try:
        if update is None:
            return
        msg = "\u26a0\ufe0f Command failed. Error logged to bot journal."
        if getattr(update, "effective_message", None) is not None:
            await update.effective_message.reply_text(msg)
        elif getattr(update, "callback_query", None) is not None:
            await update.callback_query.message.reply_text(msg)
    except Exception:
        pass



async def _safe_edit_text(q, text, **kwargs):
    """q.edit_message_text() that logs+swallows BadRequest on stale callbacks.

    PTB 22.8 raises BadRequest('Message to edit not found') / 'Query is too
    old' when callback_query.message_id references a message that no longer
    exists. The edit is purely cosmetic -- losing it does NOT break the
    conversation state machine. Never recurse; always call the real API.
    """
    try:
        return await q.edit_message_text(text, **kwargs)
    except Exception as exc:
        # Markdown entity-parse rejection: retry the SAME content as plain
        # text so the conversation step still lands instead of vanishing.
        if "parse entit" in str(exc).lower() or "can't parse" in str(exc).lower():
            logger.warning("_safe_edit_text markdown rejected (%s); retrying plain", exc)
            plain = dict(kwargs)
            plain.pop("parse_mode", None)
            try:
                return await q.edit_message_text(text, **plain)
            except Exception as exc2:
                logger.warning("_safe_edit_text plain retry failed: %s", exc2)
                return None
        logger.warning("_safe_edit_text suppressed: %s", exc)
        return None


def _tier_kb():
    """Legacy 6-step tier picker -- no longer called by /create but kept
    for back-compat with any external references.
    """
    import app
    tiers = app.db_query(
        "SELECT name, duration_days FROM tiers "
        "WHERE is_active = 1 ORDER BY name ASC, id ASC"
    )
    if not tiers:
        return None
    rows, row = [], []
    for t in tiers:
        dur = t.get("duration_days") if t.get("duration_days") else "inf"
        row.append(InlineKeyboardButton(
            f"{t['name']} ({dur}d)",
            callback_data=f"ct:{t['name']}",
        ))
        if len(row) == 1:        # one tier per row -> one-column picker layout
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("Cancel", callback_data="cx")])
    return _kb(rows)


# === 8-step /create flow keyboard builders (added 2026-10-15) ===

def _duration_kb():
    """2 rows of duration buttons (4+3) + Cancel."""
    row1 = [InlineKeyboardButton(label, callback_data=f"cd:{key}") for key, label in DURATIONS[:4]]
    row2 = [InlineKeyboardButton(label, callback_data=f"cd:{key}") for key, label in DURATIONS[4:]]
    return _kb([row1, row2, [InlineKeyboardButton("Cancel", callback_data="cx")]])


def _cap_kb():
    """1 row of 3 cap buttons + Back/Cancel."""
    row = [InlineKeyboardButton(label, callback_data=f"cc:{key}") for key, label in CAPS]
    return _kb([row,
                [InlineKeyboardButton("\u2039 Back", callback_data="cb"),
                 InlineKeyboardButton("Cancel", callback_data="cx")]])


def _speed_kb():
    """1 row of 3 speed buttons + Back/Cancel."""
    row = [InlineKeyboardButton(SPEED_PLAN_LABELS[k], callback_data=f"cs:{k}") for k in SPEED_PLAN_KEYS]
    return _kb([row,
                [InlineKeyboardButton("\u2039 Back", callback_data="cb"),
                 InlineKeyboardButton("Cancel", callback_data="cx")]])


def _device_type_kb():
    """1 row of 5 device-type buttons + Back/Cancel."""
    row = [InlineKeyboardButton(dt, callback_data=f"cdt:{dt.lower()}") for dt in DEVICE_TYPES]
    return _kb([row,
                [InlineKeyboardButton("\u2039 Back", callback_data="cb"),
                 InlineKeyboardButton("Cancel", callback_data="cx")]])


def cap_label(cap_key: str) -> str:
    """Return the display label for a cap key (for summary text)."""
    return dict(CAPS).get(cap_key, cap_key)


async def create_start(update, context):
    """/create -- 8-step ConversationHandler entry."""
    # TKT-028 diagnostic: surface exactly where /create breaks
    logger.info(
        "create_start ENTERED chat_id=%s args=%r",
        update.effective_chat.id if update.effective_chat else None,
        context.args,
    )
    try:
        for k in ("ct_name", "ct_display", "ct_duration", "ct_cap", "ct_speed",
                  "ct_device_type", "ct_notes", "ct_expires_at", "ct_tier_name"):
            context.user_data.pop(k, None)
        audit("create_start", operator=update.effective_user.username if update.effective_user else None)
        await update.message.reply_text(
            "[1/8] *Client name?*\n"
            "Type the customer slug (lowercase, no spaces, e.g. `acme-corp`). "
            "Or /cancel."
        )
    except Exception as exc:
        logger.exception("create_start RAISED %s: %s", type(exc).__name__, exc)
        await update.message.reply_text(f"create_start failed: {exc}")
        return ConversationHandler.END
    return CLIENT_NAME


async def ct_client_name_entered(update, context):
    """[2/8] client name captured -> show duration picker."""
    import re as _re
    raw = (update.message.text or "").strip().lower()
    slug = _re.sub(r"[^a-z0-9_-]+", "-", raw).strip("-")[:32] or "client"
    # Uniqueness check (per Zun msg #44105)
    import app
    existing = app.db_query("SELECT id FROM customers WHERE name = ?", (slug,))
    if existing:
        await update.message.reply_text(
            f"Customer `{slug}` already exists (id=`{existing[0]['id']}`). "
            "Pick a different name, or use /renew on the existing one."
        )
        return CLIENT_NAME  # stay in this state
    context.user_data["ct_name"] = slug
    context.user_data["ct_display"] = slug
    await update.message.reply_text(
        f"[2/8] *How long until expiry?*\nName: `{slug}`",
        reply_markup=_duration_kb(),
    )
    return DURATION


async def ct_duration_chosen(update, context):
    """[3/8] duration chosen -> show cap picker."""
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    if q.data == "cx":
        await _safe_edit_text(q, "Cancelled.")
        return ConversationHandler.END
    if q.data == "cb":
        await _safe_edit_text(q, "[1/8] *Client name?*\nType the customer slug, or /cancel.")
        return CLIENT_NAME
    duration_key = q.data.split(":", 1)[1]
    context.user_data["ct_duration"] = duration_key
    await _safe_edit_text(
        q,
        f"[3/8] *Data cap?*\nDuration: `{duration_key}`",
        reply_markup=_cap_kb(),
    )
    return CAP


async def ct_cap_chosen(update, context):
    """[4/8] cap chosen -> show speed picker."""
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    if q.data == "cx":
        await _safe_edit_text(q, "Cancelled.")
        return ConversationHandler.END
    if q.data == "cb":
        await _safe_edit_text(
            q,
            f"[2/8] *How long until expiry?*\nName: `{context.user_data.get('ct_name','')}`",
            reply_markup=_duration_kb(),
        )
        return DURATION
    cap_key = q.data.split(":", 1)[1]
    context.user_data["ct_cap"] = cap_key
    await _safe_edit_text(
        q,
        f"[4/8] *Speed plan?*\nDuration: `{context.user_data.get('ct_duration','')}` - Cap: `{cap_label(cap_key)}`",
        reply_markup=_speed_kb(),
    )
    return SPEED


async def ct_speed_chosen(update, context):
    """[5/8] speed chosen -> show device-type picker."""
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    if q.data == "cx":
        await _safe_edit_text(q, "Cancelled.")
        return ConversationHandler.END
    if q.data == "cb":
        await _safe_edit_text(
            q,
            f"[3/8] *Data cap?*\nDuration: `{context.user_data.get('ct_duration','')}`",
            reply_markup=_cap_kb(),
        )
        return CAP
    speed_key = q.data.split(":", 1)[1]
    context.user_data["ct_speed"] = speed_key
    await _safe_edit_text(
        q,
        f"[5/8] *Device type?*\nSpeed: `{SPEED_PLAN_LABELS.get(speed_key, speed_key)}`",
        reply_markup=_device_type_kb(),
    )
    return DEVICE_TYPE


async def ct_device_type_chosen(update, context):
    """[6/8] device type chosen -> show notes prompt (or skip to confirm)."""
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    if q.data == "cx":
        await _safe_edit_text(q, "Cancelled.")
        return ConversationHandler.END
    if q.data == "cb":
        await _safe_edit_text(
            q,
            f"[4/8] *Speed plan?*\nCap: `{cap_label(context.user_data.get('ct_cap','uncap'))}`",
            reply_markup=_speed_kb(),
        )
        return SPEED
    device_type = q.data.split(":", 1)[1]
    context.user_data["ct_device_type"] = device_type
    await _safe_edit_text(
        q,
        f"[6/8] *Notes? (optional)*\nDevice: `{device_type}`\n"
        "Type notes, or /skip.",
    )
    return NOTES


async def ct_notes_entered(update, context):
    """[7/8] notes captured (or /skip) -> show confirm summary."""
    if update.message and update.message.text:
        text_in = update.message.text.strip()
        if text_in.lower() == "/skip" or text_in == "":
            context.user_data["ct_notes"] = None
        else:
            context.user_data["ct_notes"] = text_in
    # Compute expiry date
    import datetime as _dt
    days_map = {"1d_trial": 1, "3d_demo": 3, "10d": 10, "14d": 14, "21d": 21, "30d": 30, "40d": 40}
    dur_key = context.user_data.get("ct_duration", "10d")
    days = days_map.get(dur_key, 10)
    expires_at = (_dt.datetime.utcnow() + _dt.timedelta(days=days)).strftime("%Y-%m-%d")
    context.user_data["ct_expires_at"] = expires_at
    # Compute tier_name (matches DB convention: {N}day_{cap}, e.g. "14day_uncap").
    # Was previously f"{dur_key}_{cap_key}" which produced "14d_uncap" (short form, no "ay")
    # and failed create_client with 400 -- DB has "14day_uncap" (id=19) not "14d_uncap".
    cap_key = context.user_data.get("ct_cap", "uncap")
    tier_name = f"{days}day_{cap_key}"
    context.user_data["ct_tier_name"] = tier_name

    name = context.user_data["ct_name"]
    summary = (
        f"*Confirm?*\n\n"
        f"Name: `{name}`\n"
        f"Tier: `{tier_name}` ({cap_label(cap_key)})\n"
        f"Speed: `{SPEED_PLAN_LABELS.get(context.user_data.get('ct_speed','standard'), 'standard')}`\n"
        f"Device: `{context.user_data.get('ct_device_type','android')}`\n"
        f"Expires: `{expires_at}`\n"
        f"EAP id: `{name}-{context.user_data.get('ct_device_type','android').lower()}`"
    )
    rows = [[InlineKeyboardButton("Confirm", callback_data="cok"),
             InlineKeyboardButton("\u2039 Back", callback_data="cb"),
             InlineKeyboardButton("Cancel", callback_data="cx")]]
    await update.message.reply_text(summary, reply_markup=_kb(rows), parse_mode=ParseMode.MARKDOWN)
    return CONFIRM


async def ct_cancel(update, context):
    """/cancel pressed at any state. Exits the /create conversation."""
    await update.message.reply_text("Cancelled.")
    return ConversationHandler.END


async def ct_confirm(update, context):
    """[8/8] confirm pressed -> call app.create_client + send creds + setup URL."""
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    if q.data == "cx":
        await _safe_edit_text(q, "Cancelled.")
        return ConversationHandler.END
    if q.data == "cb":
        await _safe_edit_text(q, "[6/8] *Notes?* (optional) Type notes, or /skip.")
        return NOTES

    name = context.user_data["ct_name"]
    tier = context.user_data["ct_tier_name"]
    cap = context.user_data["ct_cap"]
    speed = context.user_data["ct_speed"]
    device_type = context.user_data["ct_device_type"]
    notes = context.user_data.get("ct_notes")
    eap_identity = f"{name}-{device_type.lower()}"  # e.g. test-customer-android

    # Validate EAP identity uniqueness (app-layer check; UNIQUE constraint deferred per
    # the 2026-10-15 incident -- 5 multi-attribute rows for the same username are
    # correct auth data, not duplicates)
    import app
    existing_eap = app.db_query("SELECT id FROM radcheck WHERE username = ?", (eap_identity,))
    if existing_eap:
        await _safe_edit_text(
            q,
            f"EAP identity `{eap_identity}` already in use (radcheck id=`{existing_eap[0]['id']}`). "
            "Pick a different client name."
        )
        return CLIENT_NAME  # restart from step 1

    # Resolve bandwidth from speed plan
    from app import resolve_bandwidth
    try:
        down_mbps, up_mbps = resolve_bandwidth(speed, None, None)
    except Exception as e:
        await _safe_edit_text(q, f"Speed resolution failed: {e}")
        return ConversationHandler.END

    # Compute data_limit_bytes from cap
    cap_bytes_map = {"10": 10 * 1024**3, "20": 20 * 1024**3, "uncap": 0}
    data_limit_bytes = cap_bytes_map.get(cap, 0)

    try:
        from app import ClientCreate
        req = ClientCreate(
            name=name,
            display_name=context.user_data.get("ct_display", name),
            tier_name=tier,
            device_name=device_type.lower(),         # just the device part; API constructs EAP identity as f"{name}-{device_name}"
            device_type=device_type.upper(),         # store "ANDROID" / "IOS" / etc.
            speed_plan=speed,
            email=None,
            telegram_username=None,
            mac_address_1=None,
        )
        result = app.create_client(
            req, _user={"name": "bot", "role": "operator"}
        )
    except Exception as e:
        err_code = "CT_CONFIRM_DBM_FAIL"
        logger.exception("[%s] /create failed at ct_confirm: %s", err_code, e)
        await _safe_edit_text(q, f"Create failed [{err_code}]: {e}")
        return ConversationHandler.END

    cust = result.get("customer", {})
    eap_id = result.get("eap_identity")
    password = result.get("password")
    expires_at = context.user_data.get("ct_expires_at", "?")

    # Bake setup file (Windows gets a .ps1 via the TKT-BAKE path; other platforms
    # get a portal URL)
    if device_type.upper() == "WINDOWS":
        setup_url = "(bake failed -- see logs)"
        try:
            import sys, os
            sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath('/opt/vpn-portal/bot.py')), 'scripts'))
            from build_installer import build as build_installer_script
            customer_dict = {"name": name, "display_name": context.user_data.get("ct_display", name)}
            device_dict = {"device_name": eap_id, "device_type": "Windows"}
            setup_filename = f"setup-databyte-vpn-{eap_id}.ps1"
            setup_path = f"/opt/vpn-portal/www/static/baked/{setup_filename}"
            build_installer_script(customer=customer_dict, device=device_dict,
                                    out_path=setup_path, eap_identity=eap_id, password=password)
            setup_url = f"https://{SITE_FQDN}/static/baked/{setup_filename}"
        except Exception as bake_err:
            logger.warning("TKT-BAKE: failed to bake Windows installer: %s", bake_err)
    else:
        setup_url = f"https://vpn-portal.databyte.co.za/portal/devices/{cust.get('id')}"

    text = (
        f"OK Customer `{name}` created (id=`{cust.get('id')}`)\n"
        f"Tier: `{tier}`\n"
        f"Speed: `{SPEED_PLAN_LABELS.get(speed, speed)}` ({down_mbps}/{up_mbps} Mbps)\n"
        f"Device: `{device_type}`\n"
        f"Expires: `{expires_at}`\n\n"
        f"! *Self-destructs in 60s*\n\n"
        f"Server: `{SITE_FQDN}`\n"
        f"EAP identity: `{eap_id}`\n"
        f"Password: `{password}`\n"
        f"Setup: {_md(setup_url)}\n"
        f"CA cert: https://{SITE_FQDN}/certs/strongswan-ca.crt.pem"
    )
    msg = await _safe_edit_text(q, text, parse_mode=ParseMode.MARKDOWN)
    if msg is None:
        return ConversationHandler.END
    schedule_delete(context, update.effective_chat.id, msg.message_id, 60)

    # Clear draft state
    for k in ("ct_name", "ct_display", "ct_duration", "ct_cap", "ct_speed",
              "ct_device_type", "ct_notes", "ct_expires_at", "ct_tier_name"):
        context.user_data.pop(k, None)
    return ConversationHandler.END

def _resolve_customer(arg):
    """Resolve a /renew argument to a customers row. Accepts <id|name>."""
    import app
    a = str(arg).strip()
    if a.isdigit():
        rows = app.db_query(
            "SELECT id, name, tier_id, is_operator, status FROM customers WHERE id = ?",
            (int(a),),
        )
    else:
        rows = app.db_query(
            "SELECT id, name, tier_id, is_operator, status FROM customers WHERE name = ?",
            (a.lower(),),
        )
    return rows[0] if rows else None


RN_SELECT, RN_DURATION, RN_CAP, RN_CONFIRM = range(20, 24)


class RenewError(Exception):
    """Refusal from renew_customer_core; .args[0] is the operator-facing message."""


def renew_customer_core(cust: dict, new_tier: str) -> dict:
    """Extend an existing customer's expiry onto a new tier, keeping the EAP identity
    and password unchanged (2026-11-12). One write path shared by the /renew one-shot
    and the /renew wizard, so the two can never drift.

    Raises RenewError carrying the operator-facing message on any refusal.
    """
    import app
    import datetime as _dt

    if cust.get("is_operator"):
        raise RenewError("Cannot renew an operator account.")

    tier_rows = app.db_query(
        "SELECT id, name, duration_days FROM tiers WHERE name = ? AND is_active = 1",
        (new_tier,),
    )
    if not tier_rows:
        valid = app.db_query("SELECT name FROM tiers WHERE is_active = 1 ORDER BY duration_days, name")
        raise RenewError(
            "Tier `%s` not found. Active tiers: %s"
            % (new_tier, ", ".join(t["name"] for t in valid))
        )
    new_tier_row = tier_rows[0]
    old_tier_id = cust.get("tier_id")
    old_tier = app.db_query("SELECT name FROM tiers WHERE id = ?", (old_tier_id,)) if old_tier_id else None

    device_rows = app.db_query(
        "SELECT d.device_type, u.name AS eap_identity FROM devices d "
        "LEFT JOIN users u ON u.id = d.strongswan_user_id "
        "WHERE d.customer_id = ? AND d.is_active = 1 LIMIT 1",
        (cust["id"],),
    )
    if not device_rows:
        raise RenewError(
            "Customer `%s` has no active device record -- cannot determine EAP identity."
            % cust["name"]
        )
    eap_identity = device_rows[0]["eap_identity"] or "%s-%s" % (
        cust["name"], device_rows[0]["device_type"].lower())

    # 2026-10-30: true UTC epoch. Was datetime.utcnow().timestamp(), which on
    # this SAST (+2) box read naive-UTC as local -> created_at landed 2h early.
    now_ts = int(_dt.datetime.now(_dt.timezone.utc).timestamp())
    days = new_tier_row["duration_days"] or 30
    expires_at = (_dt.datetime.utcnow() + _dt.timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    app.db_exec(
        "UPDATE customers SET tier_id = ?, created_at = ?, expires_at = ?, "
        "updated_at = ?, status = 'active' WHERE id = ?",
        (new_tier_row["id"], now_ts, expires_at, now_ts, cust["id"]),
    )

    radcheck_rows = app.db_query(
        "SELECT id, username FROM radcheck WHERE username = ? OR username LIKE ?",
        (eap_identity, f"DISABLED-%{eap_identity}"),
    )
    for r in radcheck_rows:
        old_username = r["username"]
        if old_username.startswith("DISABLED-"):
            app.db_exec("UPDATE radcheck SET username = ? WHERE id = ?", (eap_identity, r["id"]))
            logger.info("renew: un-disabled radcheck id=%s (%s -> %s)", r["id"], old_username, eap_identity)

    return {
        "customer_id": cust["id"],
        "name": cust["name"],
        "old_tier": old_tier[0]["name"] if old_tier else "(none)",
        "new_tier": new_tier,
        "expires_at": expires_at,
        "eap_identity": eap_identity,
    }


def _renewed_text(res: dict) -> str:
    return (
        "OK *Renewed*\n\n"
        "Customer: `%s` (id=`%s`)\n"
        "Tier: `%s` -> `%s`\n"
        "Expires: `%s`\n"
        "EAP identity: `%s` (unchanged -- customer keeps connecting)"
        % (res["name"], res["customer_id"], res["old_tier"], res["new_tier"],
           res["expires_at"][:10], res["eap_identity"])
    )


async def cmd_renew(update, context):
    """/renew <customer_name|id> <new_tier> -- renew a customer's tier without changing the EAP identity.

    Bare /renew opens a tappable wizard (pick the client -> duration -> cap -> confirm);
    the one-shot argument form is unchanged. The customer keeps the same EAP username +
    password. The radcheck entry is un-disabled (DISABLED- prefix stripped), the tier is
    updated, the expiry is reset, and the customer's existing device config keeps working.
    """
    if context.args and len(context.args) >= 2:
        cust = _resolve_customer(context.args[0])
        if not cust:
            await update.message.reply_text(
                "Customer `%s` not found (accepts the id or the name)." % context.args[0]
            )
            return ConversationHandler.END
        try:
            res = renew_customer_core(cust, context.args[1])
        except RenewError as e:
            await update.message.reply_text(str(e.args[0]))
            return ConversationHandler.END
        audit("renew", customer_id=res["customer_id"], old_tier=res["old_tier"],
              new_tier=res["new_tier"],
              operator=update.effective_user.username if update.effective_user else None)
        await update.message.reply_text(_renewed_text(res), parse_mode=ParseMode.MARKDOWN)
        return ConversationHandler.END

    if context.args:
        await update.message.reply_text(
            "Usage: `/renew <customer_name|id> <new_tier>`\n"
            "Example: `/renew mesquita 30day_20`\n"
            "Or send a bare `/renew` to pick the client from a list.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return ConversationHandler.END

    cands = _rn_candidates()
    if not cands:
        await update.message.reply_text("No clients with an expiry to renew.")
        return ConversationHandler.END
    _rn_reset(context)
    await update.message.reply_text(_rn_pick_text(cands), parse_mode=ParseMode.MARKDOWN,
                                    reply_markup=_rn_pick_kb(cands))
    return RN_SELECT


async def cmd_creds(update, context):
    if not context.args:
        await update.message.reply_text("Usage: /creds <id|name|eap-identity>")
        return
    arg = context.args[0]
    audit("creds", arg=arg)
    import app

    if arg.isdigit():
        rows = app.db_query(
            "SELECT id, name, user_id FROM customers WHERE id = ?", (int(arg),)
        )
    else:
        rows = app.db_query(
            "SELECT id, name, user_id FROM customers WHERE name = ?", (arg,)
        )
        if not rows:
            # v2.0.1 (2026-11-24): also accept the EAP identity (users.name),
            # e.g. /creds ant-android -> customer `ant`. One identity = one customer.
            rows = app.db_query(
                "SELECT c.id AS id, c.name AS name, c.user_id AS user_id "
                "FROM customers c JOIN users u ON u.id = c.user_id "
                "WHERE u.name = ?", (arg,)
            )
    if not rows:
        await update.message.reply_text(f"No customer `{arg}`.")
        return

    customer_id = rows[0]["id"]
    user_id = rows[0].get("user_id")
    if not user_id:
        await update.message.reply_text(
            f"Customer `{rows[0]['name']}` has no EAP user linked."
        )
        return
    u = app.db_query("SELECT name FROM users WHERE id = ?", (user_id,))
    if not u:
        await update.message.reply_text(f"users row missing for id={user_id}.")
        return
    eap_identity = u[0]["name"]

    try:
        conf = open(RW_EAP_CONF).read()
    except Exception as e:
        await update.message.reply_text(f"Cannot read {RW_EAP_CONF}: {e}")
        return

    block_id = f"eap-{eap_identity}"
    block_pat = re.compile(
        rf"^\s*{re.escape(block_id)}\s*\{{[^}}]*?secret\s*=\s*\"([^\"]+)\"",
        re.MULTILINE | re.DOTALL,
    )
    m = block_pat.search(conf)
    if not m:
        await update.message.reply_text(
            f"No EAP block `{block_id}` in rw-eap.conf."
        )
        return
    password = m.group(1)

    text = (
        f"Creds for `{rows[0]['name']}` (id=`{customer_id}`)\n\n"
        f"! *Self-destructs in 60s*\n\n"
        f"Server: `{SITE_FQDN}`\n"
        f"EAP identity: `{eap_identity}`\n"
        f"Password: `{password}`"
    )
    msg = await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN)
    schedule_delete(context, update.effective_chat.id, msg.message_id, 60)


async def cmd_disable(update, context):
    if not context.args:
        await update.message.reply_text("Usage: /disable <id|name>")
        return
    arg = context.args[0]
    audit("disable", arg=arg)
    import app
    if arg.isdigit():
        cid = int(arg)
    else:
        rows = app.db_query("SELECT id FROM customers WHERE name = ?", (arg,))
        if not rows:
            await update.message.reply_text(f"No customer `{arg}`.")
            return
        cid = rows[0]["id"]
    app.db_exec("UPDATE customers SET is_active = 0 WHERE id = ?", (cid,))
    await update.message.reply_text(f"Disabled customer id=`{cid}`.")


async def cmd_enable(update, context):
    if not context.args:
        await update.message.reply_text("Usage: /enable <id|name>")
        return
    arg = context.args[0]
    audit("enable", arg=arg)
    import app
    if arg.isdigit():
        cid = int(arg)
    else:
        rows = app.db_query("SELECT id FROM customers WHERE name = ?", (arg,))
        if not rows:
            await update.message.reply_text(f"No customer `{arg}`.")
            return
        cid = rows[0]["id"]
    app.db_exec("UPDATE customers SET is_active = 1 WHERE id = ?", (cid,))
    await update.message.reply_text(f"Enabled customer id=`{cid}`.")


def _parse_duration(text, default_minutes=1440):
    """'30m' / '2h' / '7d' / '90' -> minutes. Raises ValueError on junk."""
    s = (text or "").strip().lower()
    if not s:
        return default_minutes
    unit = s[-1]
    try:
        if unit == "m":
            n = int(s[:-1])
        elif unit == "h":
            n = int(s[:-1]) * 60
        elif unit == "d":
            n = int(s[:-1]) * 1440
        else:
            n = int(s)
    except ValueError:
        raise ValueError("duration must look like 30m, 2h, 7d or a number of minutes")
    if n <= 0 or n > 60 * 24 * 30:
        raise ValueError("duration must be between 1 minute and 30 days")
    return n


def _do_freeze(arg, minutes, actor, reason=None):
    """Freeze + drop the live sessions. Raises ValueError; returns the result dict."""
    import freeze as freeze_mod
    conn = freeze_mod.connect()
    try:
        res = freeze_mod.freeze(conn, arg, minutes, actor=actor, reason=reason)
    finally:
        conn.close()
    kicked = 0
    for ident in res["identities"]:
        try:
            ok, _msg = disconnect_via_coa(ident)
            kicked += 1 if ok else 0
        except Exception as e:
            logger.warning(f"freeze: disconnect {ident} failed: {e}")
    res["kicked"] = kicked
    return res


def _do_unfreeze(arg, actor):
    """Lift a freeze. Raises ValueError; returns the result dict."""
    import freeze as freeze_mod
    conn = freeze_mod.connect()
    try:
        return freeze_mod.unfreeze(conn, arg, actor=actor)
    finally:
        conn.close()


def _operator(update):
    u = getattr(update, "effective_user", None)
    return getattr(u, "username", None) or (str(u.id) if u else "operator")


def _freeze_result_text(res, reason=None):
    return (f"❄ Frozen `{res['customer']}` (id={res['customer_id']}) - "
            f"{len(res['identities'])} identity(ies), lifts {res['until']} UTC, "
            f"{res.get('kicked', 0)} live session(s) dropped.\n"
            f"Credentials unchanged; `/unfreeze {res['customer']}` to lift early."
            + (f"\nNote: {reason}" if reason else ""))


# ---------------------------------------------------------------------------
# /freeze + /unfreeze wizards: tap the person instead of typing a name.
# Typed forms still work: /freeze <id|name> [30m|2h|7d] [reason].
# ---------------------------------------------------------------------------
def _fz_picker():
    """(text, keyboard) listing clients; already-frozen ones are marked."""
    import freeze as freeze_mod
    custs = _pd_customers()
    conn = freeze_mod.connect()
    try:
        frozen = {r["name"] for r in freeze_mod.frozen_customers(conn)}
    finally:
        conn.close()
    if not custs:
        return "No clients found.", None
    kb = [[InlineKeyboardButton(("❄ " if c["name"] in frozen else "") + (c.get("display_name") or c["name"]),
                                callback_data="fz:%s" % c["id"])] for c in custs[:40]]
    kb.append([InlineKeyboardButton("Cancel", callback_data="fzx")])
    return ("*Freeze a client* — tap the person to freeze:\n\n"
            "already-frozen clients are marked with ❄. `/freeze <name> [30m|2h|7d]` still works."), InlineKeyboardMarkup(kb)


def _fz_dur_kb():
    kb = [[InlineKeyboardButton(label, callback_data="fzd:%d" % mins)] for label, mins in FZ_DURATIONS]
    kb.append([InlineKeyboardButton("« Back", callback_data="fzb"),
               InlineKeyboardButton("Cancel", callback_data="fzx")])
    return InlineKeyboardMarkup(kb)


def _fz_clear(context):
    for k in ("fz_cid", "fz_name", "fz_min", "fz_label"):
        context.user_data.pop(k, None)


async def fz_pick(update, context):
    """Entry point: /freeze with no arguments -> the client picker."""
    text, kb = _fz_picker()
    if kb is None:
        await update.message.reply_text(text)
        return ConversationHandler.END
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
    return FZ_PICK


async def fz_person(update, context):
    q = update.callback_query
    await q.answer()
    cid = int(q.data.split(":", 1)[1])
    import app
    row = app.db_query("SELECT id, name, display_name FROM customers WHERE id = ?", (cid,))
    if not row:
        await _safe_edit_text(q, "That client no longer exists.")
        return ConversationHandler.END
    c = row[0]
    context.user_data["fz_cid"] = c["id"]
    context.user_data["fz_name"] = c.get("display_name") or c["name"]
    await _safe_edit_text(q, "*Freeze %s* — for how long?" % _md(context.user_data["fz_name"]),
                          parse_mode=ParseMode.MARKDOWN, reply_markup=_fz_dur_kb())
    return FZ_DUR


async def fz_duration(update, context):
    q = update.callback_query
    await q.answer()
    if q.data == "fzb":
        text, kb = _fz_picker()
        await _safe_edit_text(q, text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
        return FZ_PICK
    minutes = int(q.data.split(":", 1)[1])
    label = dict((m, l) for l, m in FZ_DURATIONS).get(minutes, "%d min" % minutes)
    context.user_data["fz_min"] = minutes
    context.user_data["fz_label"] = label
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("❄ Freeze now", callback_data="fzy")],
        [InlineKeyboardButton("« Back", callback_data="fzb"),
         InlineKeyboardButton("Cancel", callback_data="fzx")]])
    await _safe_edit_text(q,
        "*Confirm freeze*\n\nClient: *%s*\nFor: *%s*\n\nNew tunnels are refused immediately and live "
        "sessions are dropped. Credentials are never touched. The paid clock pauses "
        "while frozen." % (_md(context.user_data["fz_name"]), label),
        parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
    return FZ_CONFIRM


async def fz_confirm(update, context):
    q = update.callback_query
    await q.answer()
    if q.data == "fzx":
        _fz_clear(context)
        await _safe_edit_text(q, "Freeze cancelled.")
        return ConversationHandler.END
    cid = context.user_data.get("fz_cid")
    minutes = context.user_data.get("fz_min")
    if not cid or not minutes:
        await _safe_edit_text(q, "Freeze session expired — run /freeze again.")
        return ConversationHandler.END
    audit("freeze", arg=str(cid), minutes=minutes, via="wizard")
    try:
        res = _do_freeze(cid, minutes, actor="telegram:" + _operator(update))
    except ValueError as e:
        await _safe_edit_text(q, "Freeze refused: %s" % e)
        _fz_clear(context)
        return ConversationHandler.END
    await _safe_edit_text(q, _freeze_result_text(res), parse_mode=ParseMode.MARKDOWN)
    _fz_clear(context)
    return ConversationHandler.END


async def fz_cancel(update, context):
    _fz_clear(context)
    await update.message.reply_text("Freeze cancelled.")
    return ConversationHandler.END


def _ufz_picker():
    """(text, keyboard) listing only frozen clients, with their lift time."""
    import freeze as freeze_mod
    conn = freeze_mod.connect()
    try:
        rows = freeze_mod.frozen_customers(conn)
    finally:
        conn.close()
    if not rows:
        return "No client is currently frozen.", None
    kb = [[InlineKeyboardButton("%s (lifts %s)" % ((r.get("display_name") or r["name"]), r["until_dt"]),
                                callback_data="ufz:%s" % r["id"])] for r in rows[:40]]
    kb.append([InlineKeyboardButton("Cancel", callback_data="ufzx")])
    return ("*Unfreeze a client* — tap the person to lift the freeze:\n\n"
            "Credentials were never changed, so the device reconnects as-is."), InlineKeyboardMarkup(kb)


async def ufz_pick(update, context):
    """Entry point: /unfreeze with no arguments -> the frozen-client picker."""
    text, kb = _ufz_picker()
    if kb is None:
        await update.message.reply_text(text)
        return ConversationHandler.END
    await update.message.reply_text(text, parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
    return UFZ_PICK


async def ufz_person(update, context):
    q = update.callback_query
    await q.answer()
    cid = int(q.data.split(":", 1)[1])
    context.user_data["ufz_cid"] = cid
    kb = InlineKeyboardMarkup([[InlineKeyboardButton("☀ Lift the freeze", callback_data="ufzy")],
                               [InlineKeyboardButton("Cancel", callback_data="ufzx")]])
    await _safe_edit_text(q, "Lift the freeze for client id `%d`?\n\nTheir paid clock resumes and the "
                             "frozen time is returned." % cid,
                          parse_mode=ParseMode.MARKDOWN, reply_markup=kb)
    return UFZ_CONFIRM


async def ufz_confirm(update, context):
    q = update.callback_query
    await q.answer()
    cid = context.user_data.get("ufz_cid")
    if q.data == "ufzx":
        context.user_data.pop("ufz_cid", None)
        await _safe_edit_text(q, "Unfreeze cancelled.")
        return ConversationHandler.END
    if not cid:
        await _safe_edit_text(q, "Unfreeze session expired — run /unfreeze again.")
        return ConversationHandler.END
    audit("unfreeze", arg=str(cid), via="wizard")
    try:
        res = _do_unfreeze(cid, actor="telegram:" + _operator(update))
    except ValueError as e:
        await _safe_edit_text(q, "Unfreeze refused: %s" % e)
        context.user_data.pop("ufz_cid", None)
        return ConversationHandler.END
    if not res["identities"]:
        await _safe_edit_text(q, "Not frozen: `%s`." % _md(res["customer"]), parse_mode=ParseMode.MARKDOWN)
    else:
        clock = res.get("clock") or {}
        extra = (" Clock resumed → expires %s." % clock["expires_at"]) if clock.get("compensated_seconds") else ""
        await _safe_edit_text(q, "☀ Unfrozen `%s` — %d identity(ies) released.%s"
                              % (_md(res["customer"]), len(res["identities"]), extra),
                              parse_mode=ParseMode.MARKDOWN)
    context.user_data.pop("ufz_cid", None)
    return ConversationHandler.END


async def ufz_cancel(update, context):
    context.user_data.pop("ufz_cid", None)
    await update.message.reply_text("Unfreeze cancelled.")
    return ConversationHandler.END


async def cmd_freeze(update, context):
    """TEMP suspend: deny NEW authentications until the duration elapses.

    No arguments -> the tap-to-pick wizard. With arguments, freezes immediately.
    Credentials are never touched (see freeze.py) -- unfreeze is a delete, so
    the device reconnects with the profile it already has.
    """
    if not context.args:
        return await fz_pick(update, context)
    arg = context.args[0]
    dur = context.args[1] if len(context.args) > 1 else "24h"
    reason = " ".join(context.args[2:]) or None
    try:
        minutes = _parse_duration(dur)
    except ValueError as e:
        await update.message.reply_text(f"Bad duration: {e}")
        return ConversationHandler.END
    audit("freeze", arg=arg, minutes=minutes)
    try:
        res = _do_freeze(arg, minutes, actor="telegram:" + _operator(update), reason=reason)
    except ValueError as e:
        await update.message.reply_text(f"Freeze refused: {e}")
        return ConversationHandler.END
    await update.message.reply_text(_freeze_result_text(res, reason), parse_mode=ParseMode.MARKDOWN)
    return ConversationHandler.END


async def cmd_unfreeze(update, context):
    """No arguments -> pick a frozen client from buttons; with an argument, lifts immediately."""
    if not context.args:
        return await ufz_pick(update, context)
    arg = context.args[0]
    audit("unfreeze", arg=arg)
    try:
        res = _do_unfreeze(arg, actor="telegram:" + _operator(update))
    except ValueError as e:
        await update.message.reply_text(f"Unfreeze refused: {e}")
        return ConversationHandler.END
    if not res["identities"]:
        await update.message.reply_text(f"`{res['customer']}` was not frozen.")
        return ConversationHandler.END
    await update.message.reply_text(
        f"☀ Unfrozen `{res['customer']}` - {len(res['identities'])} identity(ies) released. "
        f"Credentials were never changed; the device reconnects with its existing profile."
    )
    return ConversationHandler.END


def disconnect_via_coa(eap_identity: str, block_seconds: int = 0) -> tuple[bool, str]:
    """Send a Disconnect-Request to charon's DAE plugin (UDP 127.0.0.1:3799).

    Shared between /disconnect (typed) and cb_disconnect (inline button).

    Architecture (verified 2026-09-22 13:36 UTC):
    - charon (NOT FreeRADIUS) owns UDP 3799. FreeRADIUS has NO `coa`
      virtual server enabled; sites-enabled/ has only `default` +
      `inner-tunnel`. So CoA/Disconnect packets hit charon's DAE plugin
      directly, with the DAE shared secret read from the environment
      variable `DAE_SECRET` (supplied by /etc/vpn-portal.env on the host;
      the same value lives in /root/.strongswan-dae-secret, mounted into
      the strongswan container via 10-eap-radius.conf). Never hardcoded.
    - charon's DAE plugin (RFC 5176) matches Disconnect-Request
      against active IKE_SAs by EITHER Acct-Session-Id OR
      Framed-IP-Address. User-Name alone does NOT match (charon
      doesn't keep a User-Name -> IKE_SA index). Calling-Station-Id
      also doesn't match. This is why the v2.4.0/v2.4.1 bot got
      CoA-NAK: it sent User-Name only.
    - Command must be "disconnect" (RFC 5176 Disconnect-Request,
      code 40), NOT "coa" (CoA-Request, code 43). charon's DAE
      just NAKs CoA-Request without processing it. quota-monitor.py
      uses the same Disconnect-Request + Acct-Session-Id pattern.
    - If block_seconds > 0, ALSO inserts an Auth-Type=Reject row in
      radcheck (immediate Access-Reject at FreeRADIUS layer) and adds
      an iptables DROP rule for the source IP (blocks UDP 500/4500 at
      network layer). Both layers revert via threading.Timer after
      block_seconds. See _block_user docstring.

    Sync subprocess blocks the event loop briefly (~10s max) — acceptable
    for an admin tool with infrequent disconnects.
    """
    if not eap_identity or eap_identity == "?":
        return False, "Invalid EAP identity (empty or '?'). Button data malformed."
    secret = os.environ.get("DAE_SECRET", "")
    if not secret:
        return False, "DAE secret not configured (set DAE_SECRET in /etc/vpn-portal.env)."
    calling_station_id = ""

    # Build attributes for charon DAE matching. Start with User-Name
    # (charon uses it for the audit log entry, even if it doesn't match
    # the IKE_SA). Then look up Acct-Session-Id + Framed-IP-Address +
    # Calling-Station-Id from radacct where the session is still active
    # (acctstoptime IS NULL). Calling-Station-Id is used by the block
    # layer (iptables DROP) but NOT by charon DAE (which only matches
    # on Acct-Session-Id OR Framed-IP-Address).
    attrs = [f"User-Name={eap_identity}"]
    try:
        import app
        rows = app.db_query(
            "SELECT acctsessionid, framedipaddress, callingstationid FROM radacct "
            "WHERE username = ? AND acctstoptime IS NULL "
            "ORDER BY acctstarttime DESC LIMIT 1",
            (eap_identity,),
        )
        if rows:
            row = rows[0]
            if row.get("acctsessionid"):
                attrs.append(f"Acct-Session-Id={row['acctsessionid']}")
            if row.get("framedipaddress"):
                attrs.append(f"Framed-IP-Address={row['framedipaddress']}")
            calling_station_id = row.get("callingstationid", "") or ""
            logger.info(
                f"disconnect_via_coa: {eap_identity} -> "
                f"session_id={row.get('acctsessionid')!r} "
                f"vip={row.get('framedipaddress')!r} "
                f"src_ip={calling_station_id!r}"
            )
        else:
            logger.warning(f"disconnect_via_coa: no active radacct row for {eap_identity!r} (will NAK)")
    except Exception as e:
        logger.warning(f"disconnect_via_coa: radacct lookup failed: {e}")

    cmd = ["/usr/bin/sudo", "/usr/bin/radclient", "127.0.0.1:3799", "disconnect", secret]
    try:
        res = subprocess.run(
            cmd,
            input="\n".join(attrs) + "\n",
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode == 0 and block_seconds > 0:
            # Two-layer block: Auth-Type=Reject (RADIUS) + iptables DROP
            # (network). Either alone would defeat Android's auto-reconnect;
            # both together is bulletproof. See _block_user docstring.
            try:
                _block_user(eap_identity, calling_station_id, block_seconds)
                src_note = (
                    f" (src IP {calling_station_id})"
                    if calling_station_id else ""
                )
                return True, (
                    f"Disconnect sent + user blocked for {block_seconds}s"
                    f"{src_note} (Auth-Type=Reject + iptables DROP, "
                    f"both revert in {block_seconds}s)."
                )
            except Exception as e:
                logger.warning(
                    f"disconnect_via_coa: failed to block "
                    f"{eap_identity} after disconnect: {e}"
                )
                # Fall through — disconnect itself succeeded, only
                # the block didn't apply.

        if res.returncode == 0:
            return True, f"Disconnect sent for `{eap_identity}`."
        # Non-zero exit. Capture stderr (preferred) or stdout for the cause.
        # Disconnect-NAK (no matching IKE_SA, etc) shows up here.
        out = (res.stderr or res.stdout or "<empty>").strip()[:500]
        return False, f"Disconnect `{eap_identity}` failed (rc={res.returncode}):\n`{out}`"
    except subprocess.TimeoutExpired:
        return False, "Disconnect timed out after 10s."
    except Exception as e:
        return False, f"Disconnect error: {e}"


async def cmd_disconnect(update, context):
    """Disconnect an active customer session via CoA (typed command)."""
    if not context.args:
        await update.message.reply_text("Usage: /disconnect <name>")
        return
    arg = context.args[0]
    audit("disconnect", arg=arg)
    import app

    rows = app.db_query(
        "SELECT u.name AS eap_identity FROM customers c "
        "JOIN users u ON c.user_id = u.id "
        "WHERE c.id = ? OR c.name = ? LIMIT 1",
        (int(arg) if arg.isdigit() else 0, arg),
    )
    if not rows:
        await update.message.reply_text(f"No customer matches `{arg}`.")
        return
    eap_identity = rows[0]["eap_identity"]
    ok, msg = disconnect_via_coa(eap_identity, block_seconds=DISCONNECT_BLOCK_SECONDS)
    await update.message.reply_text(msg, parse_mode=ParseMode.MARKDOWN)


async def cb_disconnect(update, context):
    """Handle [Disconnect] button press on /sessions inline keyboard.

    callback_data format: "disc:<eap_identity>".
    """
    query = update.callback_query
    await query.answer("Disconnecting…")  # dismisses Telegram loading spinner
    parts = query.data.split(":", 1)
    eap_identity = parts[1] if len(parts) > 1 else ""
    audit("disconnect_inline", eap_identity=eap_identity)
    ok, msg = disconnect_via_coa(eap_identity, block_seconds=DISCONNECT_BLOCK_SECONDS)
    # Edit the original message so the button disappears after action.
    await _safe_edit_text(query, msg, parse_mode=ParseMode.MARKDOWN)


async def cmd_logs(update, context):
    n = 30
    if context.args:
        try:
            n = max(1, min(200, int(context.args[0])))
        except (TypeError, ValueError):
            await update.message.reply_text("Usage: /logs [count]")
            return
    audit("logs")
    import app
    from datetime import datetime, timezone, timedelta
    SAST = timezone(timedelta(hours=2))
    # authdate is host-local (SAST), not UTC (audit 2026-11-05)
    cutoff = (datetime.now(SAST) - timedelta(days=7)).replace(tzinfo=None)

    auths = app.db_query(
        "SELECT authdate, username, reply "
        "FROM radpostauth "
        "WHERE authdate >= ? "
        "AND username NOT LIKE 'zzcanary-%' "
        "AND username NOT LIKE 'zzeap-%' "
        "AND username NOT LIKE 'zzfmt-%' "
        "AND username NOT LIKE 'zzspike%' "
        "ORDER BY authdate DESC LIMIT ?",
        (cutoff, n),
    )
    if not auths:
        await update.message.reply_text("No auth events in the last 7 days.")
        return
    lines = [f"*Recent Logs* (last {len(auths)}, last 7d)", ""]
    for r in auths:
        ad = r.get("authdate")
        if isinstance(ad, str):
            ad = datetime.strptime(ad, "%Y-%m-%d %H:%M:%S")
        if ad.tzinfo is None:
            # authdate is written in host-local time (SAST), not UTC (audit 2026-11-05).
            ad = ad.replace(tzinfo=SAST)
        ad_sast = ad.astimezone(SAST).strftime("%Y-%m-%d %H:%M")
        reply = r.get("reply") or "?"
        icon = "\u2705" if "Accept" in reply else "\u274c"
        user = r.get("username") or "?"
        lines.append(f"{ad_sast} SAST \u00b7 {icon} `{user}` \u00b7 {_md(reply)}")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)



async def cmd_orphans(update, context):
    """Report sync drift between radcheck / users / devices / customers."""
    audit("orphans")
    import app
    from datetime import datetime, timezone, timedelta
    SAST = timezone(timedelta(hours=2))

    chain = app.db_query("""
        SELECT r.UserName AS radcheck, u.id AS users_id, d.id AS devices_id,
               c.id AS customers_id, c.name AS customers_name
        FROM radcheck r
        LEFT JOIN users u ON u.name COLLATE utf8mb4_unicode_ci = r.UserName COLLATE utf8mb4_unicode_ci
        LEFT JOIN devices d ON d.strongswan_user_id = u.id
        LEFT JOIN customers c ON c.id = d.customer_id
        WHERE r.Attribute = 'Cleartext-Password' AND r.Value NOT LIKE 'DISABLED-%'
        ORDER BY r.UserName
    """)
    broken = [r for r in chain if not (r['users_id'] and r['devices_id'] and r['customers_id'])]

    users_no_device = app.db_query("""
        SELECT u.id, u.name FROM users u
        LEFT JOIN devices d ON d.strongswan_user_id = u.id
        WHERE d.id IS NULL ORDER BY u.id
    """)
    broken_devices = app.db_query("""
        SELECT d.id, d.strongswan_user_id, d.customer_id, d.device_name
        FROM devices d LEFT JOIN customers c ON c.id = d.customer_id
        WHERE c.id IS NULL ORDER BY d.id
    """)
    customers_no_devices = app.db_query("""
        SELECT c.id, c.name FROM customers c
        WHERE c.is_operator = 0
          AND NOT EXISTS (SELECT 1 FROM devices d WHERE d.customer_id = c.id)
        ORDER BY c.id
    """)
    users_no_radcheck = app.db_query("""
        SELECT u.id, u.name FROM users u
        LEFT JOIN radcheck r ON r.UserName COLLATE utf8mb4_unicode_ci = u.name COLLATE utf8mb4_unicode_ci
            AND r.Attribute = 'Cleartext-Password'
        WHERE r.UserName IS NULL ORDER BY u.id
    """)

    lines = ["*Orphan audit*", ""]
    if broken:
        lines.append(f"*Chain broken ({len(broken)}):*")
        for r in broken:
            status = []
            if not r['users_id']: status.append("NO users")
            if not r['devices_id']: status.append("NO device")
            if not r['customers_id']: status.append("NO customer")
            lines.append(f"- `{r['radcheck']}` -> {', '.join(status)}")
        lines.append("")
    else:
        lines.append(f"*radcheck chain:* all {len(chain)} entries fully linked \u2705")
        lines.append("")

    if users_no_device:
        lines.append("*users with no device:*")
        for r in users_no_device:
            lines.append(f"- users.id={r['id']} `{r['name']}`")
        lines.append("")
    if broken_devices:
        lines.append("*devices with phantom customer:*")
        for r in broken_devices:
            lines.append(f"- device.id={r['id']} (`{r['device_name']}`) -> customer_id={r['customer_id']} (DELETED)")
        lines.append("")
    if customers_no_devices:
        lines.append("*customers with no devices (potential dead):*")
        for r in customers_no_devices:
            lines.append(f"- customer.id={r['id']} `{r['name']}`")
        lines.append("")

    if users_no_radcheck:
        lines.append("*users with no radcheck (orphan, no EAP identity):*")
        for r in users_no_radcheck:
            lines.append(f"- users.id={r['id']} `{r['name']}`")
        lines.append("")

    if not (broken or users_no_device or broken_devices or customers_no_devices or users_no_radcheck):
        lines.append("\u2705 No drift detected.")
        lines.append("")
    lines.append(f"Run at {datetime.now(SAST).strftime('%Y-%m-%d %H:%M')} SAST")
    text = "\n".join(lines)
    # safe_md_send falls back to plain text if Telegram rejects the entity
    # parse, so the audit always reaches Zun instead of vanishing.
    await safe_md_send(update.message, text)


async def cmd_deleteuser(update, context):
    """Delete a customer + sweep ALL associated auth.

    Sweeps (per 'sweep everything on a client delete'):
      - radcheck: bare-name DISABLED- sentinel + every <customer>-<device> row
      - users: every device-suffixed name linked via devices.strongswan_user_id
      - radusergroup + radreply: same identity set as radcheck
      - devices: every device where customer_id = X
      - EAP blocks: bare-name (if present) + every device-suffixed name
      - customers: the customer row itself

    HOT-244: refuses is_operator=1 customers (hard, no override).
    Requires 'force' flag if customer has active sessions.
    """
    if not context.args:
        await update.message.reply_text("Usage: `/deleteuser <id|name> [force]`", parse_mode=ParseMode.MARKDOWN)
        return
    audit("deleteuser", arg=context.args)
    import app
    import re

    arg = context.args[0]
    force = len(context.args) > 1 and context.args[1].lower() == "force"

    # 1. Look up customer
    if arg.isdigit():
        rows = app.db_query("SELECT * FROM customers WHERE id = ?", (int(arg),))
    else:
        rows = app.db_query("SELECT * FROM customers WHERE name = ?", (arg,))
    if not rows:
        # 2026-10-25 fix (triage): the argument may be a users.id or an EAP
        # identity rather than a customer. A flat "No customer" reads like the
        # customer is missing, which sent the operator hunting the wrong
        # entity. Name the entity that actually matched.
        hint = "\nNo customer and no user match that argument."
        if arg.isdigit():
            urow = app.db_query(
                "SELECT id, name FROM users WHERE id = ?", (int(arg),))
        else:
            urow = app.db_query(
                "SELECT id, name FROM users WHERE name = ?", (arg,))
        if urow:
            hint = (f"\nThat is a USER (users.id={urow[0]['id']}), not a customer. "
                    f"Use `/cleanup_orphans {urow[0]['id']}` to retire it.")
        await update.message.reply_text(f"No customer `{arg}`.{hint}")
        return
    c = rows[0]
    bare_name = c['name']

    # 2. HOT-244: refuse operator customers -- hard, no override
    if c.get("is_operator"):
        await update.message.reply_text(
            f"\u274c REFUSED: customer `{c['name']}` is an operator account (is_operator=1). "
            f"Operator customers cannot be deleted via this command. "
            f"Use the portal admin UI for operator changes."
        )
        return

    # 3. Active sessions check
    active = app.db_query(
        "SELECT COUNT(*) AS n FROM radacct WHERE UserName IN ("
        "  SELECT u.name FROM users u INNER JOIN devices d ON d.strongswan_user_id = u.id "
        "  WHERE d.customer_id = ?) AND AcctStopTime IS NULL",
        (c['id'],)
    )
    active_n = active[0]['n'] if active else 0
    if active_n > 0 and not force:
        await update.message.reply_text(
            f"\u26a0\ufe0f Customer `{c['name']}` has {active_n} active session(s). "
            f"Disconnect first with `/disconnect {c['name']}` or run "
            f"`/deleteuser {c['name']} force` to delete anyway."
        )
        return

    # 4. Collect ALL usernames to sweep (bare + every device-suffixed)
    radcheck_names = app.db_query(
        "SELECT DISTINCT UserName FROM radcheck "
        "WHERE UserName = ? OR UserName LIKE ?",
        (bare_name, bare_name + '-%')
    )
    usernames = set(r['UserName'] for r in radcheck_names)
    user_rows = app.db_query(
        "SELECT u.id, u.name FROM users u "
        "INNER JOIN devices d ON d.strongswan_user_id = u.id WHERE d.customer_id = ?",
        (c['id'],)
    )
    # Fix 2026-10-17 (HOT-273 follow-up): also include orphan users (no device) whose
    # name matches the customer's name pattern. The INNER JOIN above misses them,
    # leaving "doubly-orphaned" users (radcheck wiped but users row survives) after
    # /deleteuser. Same gap exists in delete_customer (HTTP, app.py:2882) and
    # bulk_action.py (LXC 903, scripts/bulk_action.py:226).
    orphan_user_rows = app.db_query(
        "SELECT u.id, u.name FROM users u "
        "WHERE NOT EXISTS (SELECT 1 FROM devices d WHERE d.strongswan_user_id = u.id) "
        "AND (u.name = ? OR u.name LIKE ?)",
        (bare_name, bare_name + '-%')
    )
    user_rows.extend(orphan_user_rows)
    for u in user_rows:
        usernames.add(u['name'])
    usernames.add(bare_name)

    device_rows = app.db_query("SELECT id FROM devices WHERE customer_id = ?", (c['id'],))

    # 5. Transactional DB sweep
    try:
        with app.portal_auth._engine().begin() as conn:
            wrapped = app.portal_auth._Conn(conn)
            for un in usernames:
                wrapped.execute("DELETE FROM radcheck WHERE UserName = ?", (un,))
                # 2026-10-30: a full delete must also sweep the RADIUS group +
                # reply rows (matches remove_customer_radcheck_and_usergroup and
                # /cleanup_orphans) -- otherwise every delete leaves orphan rows.
                wrapped.execute("DELETE FROM radusergroup WHERE username = ?", (un,))
                wrapped.execute("DELETE FROM radreply WHERE username = ?", (un,))
            for u in user_rows:
                wrapped.execute("DELETE FROM users WHERE id = ?", (u['id'],))
            for d in device_rows:
                wrapped.execute("DELETE FROM devices WHERE id = ?", (d['id'],))
            wrapped.execute("DELETE FROM customers WHERE id = ?", (c['id'],))
    except Exception as e:
        await update.message.reply_text(f"\u274c Delete failed: {e}")
        return

    # 6. Remove ALL EAP blocks (binary-mode atomic write pattern)
    if usernames:
        conf = app.read_rw_eap_conf()
        for un in usernames:
            pat = re.compile(rf"\n?\s*eap-{re.escape(un)}\s*\{{[^{{}}]*?\}}\n?", re.DOTALL)
            conf = pat.sub('', conf, count=1)
        if 'secrets {' in conf and 'connections {' in conf and conf.rstrip().endswith('}'):
            app.write_rw_eap_conf(conf)

    # 7. Reload charon
    app.reload_charon_creds()

    # 8. Report
    sorted_names = sorted(usernames)
    lines = [
        f"*Customer `{c['name']}` deleted (full sweep).*",
        f"- id: {c['id']}",
        f"- radcheck rows removed: {len(usernames)} ({', '.join(f'`{n}`' for n in sorted_names)})",
        "- radusergroup + radreply rows removed for the same identities",
        f"- users rows removed: {len(user_rows)}",
        f"- devices rows removed: {len(device_rows)}",
        f"- EAP blocks removed: up to {len(usernames)} (only present ones actually deleted)",
        "- charon reloaded",
    ]
    if active_n > 0:
        lines.append(f"_Note: {active_n} active session(s) were force-terminated by 'force'._")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)




async def cmd_cleanup_orphans(update, context):
    """Retire orphan users (users with no device) by explicit user IDs.

    Refuses:
      - Users that have a device (not orphans) -- use /deleteuser
      - HOT-244 operator accounts (zun-*, zunaid-*)

    Usage:
      /cleanup_orphans <user_id> [<user_id> ...]
      /cleanup_orphans all          # retire all current users_no_device (warning)
      /cleanup_orphans all force    # same, skip the warning

    Pattern: same DELETE-in-transaction as /tmp/nuke_orphans.py, but bot-driven.
    Whitelist-only (chat_id 7748884597).
    """
    if not context.args:
        await update.message.reply_text(
            "Usage: `/cleanup_orphans <user_id> [<user_id> ...]`\n"
            "       `/cleanup_orphans all` (retire all current users_no_device, requires `force`)",
            parse_mode=ParseMode.MARKDOWN,
        )
        return
    audit("cleanup_orphans", args=list(context.args))
    import app

    args_lower = [a.lower() for a in context.args]
    force = "force" in args_lower
    is_all = "all" in args_lower

    if is_all:
        rows = app.db_query("""
            SELECT u.id, u.name FROM users u
            LEFT JOIN devices d ON d.strongswan_user_id = u.id
            WHERE d.id IS NULL ORDER BY u.id
        """)
        if not rows:
            await update.message.reply_text("*No orphans. Nothing to clean.*", parse_mode=ParseMode.MARKDOWN)
            return
        if not force:
            ids_str = ", ".join(f"`{r['id']}`" for r in rows)
            await update.message.reply_text(
                f"\u26a0\ufe0f About to retire {len(rows)} orphan user(s): {ids_str}\n"
                f"Pass `force` to confirm: `/cleanup_orphans all force`",
                parse_mode=ParseMode.MARKDOWN,
            )
            return
        ids = [r['id'] for r in rows]
        names = [r['name'] for r in rows]
    else:
        try:
            ids = [int(a) for a in context.args if a.lower() != "force"]
        except ValueError:
            await update.message.reply_text("\u274c Invalid: user IDs must be integers.", parse_mode=ParseMode.MARKDOWN)
            return
        if not ids:
            await update.message.reply_text("\u274c No user IDs given.", parse_mode=ParseMode.MARKDOWN)
            return
        ph = ",".join(["?"] * len(ids))
        rows = app.db_query(f"SELECT id, name FROM users WHERE id IN ({ph})", ids)
        if not rows:
            await update.message.reply_text(f"\u274c No users found for ids: {_md(ids)}", parse_mode=ParseMode.MARKDOWN)
            return
        found_ids = set(r['id'] for r in rows)
        missing = [i for i in ids if i not in found_ids]
        if missing:
            await update.message.reply_text(f"\u274c Users not found: {_md(missing)}", parse_mode=ParseMode.MARKDOWN)
            return
        names = [r['name'] for r in rows]

    # Pre-check: not orphans (have device) -- refuse
    ph = ",".join(["?"] * len(ids))
    non_orphans = app.db_query(f"""
        SELECT u.id, u.name FROM users u
        INNER JOIN devices d ON d.strongswan_user_id = u.id
        WHERE u.id IN ({ph})
    """, ids)
    if non_orphans:
        bad = ", ".join(f"`{r['name']}`" for r in non_orphans)
        await update.message.reply_text(
            f"\u274c REFUSED: these have devices (not orphans): {bad}\n"
            f"Use `/deleteuser` to remove customers with devices.",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    # Pre-check: HOT-244 operators
    op_rows = app.db_query(f"""
        SELECT u.id, u.name FROM users u
        INNER JOIN customers c ON c.user_id = u.id
        WHERE u.id IN ({ph}) AND c.is_operator = 1
    """, ids)
    if op_rows:
        bad = ", ".join(f"`{r['name']}`" for r in op_rows)
        await update.message.reply_text(
            f"\u274c REFUSED: these are operator accounts (HOT-244): {bad}",
            parse_mode=ParseMode.MARKDOWN,
        )
        return

    # Execute DELETE in transaction
    try:
        with app.portal_auth._engine().begin() as conn:
            wrapped = app.portal_auth._Conn(conn)
            ph_n = ",".join(["?"] * len(names))
            r1 = wrapped.execute(f"DELETE FROM radcheck WHERE username IN ({ph_n})", names)
            r2 = wrapped.execute(f"DELETE FROM users WHERE id IN ({ph})", ids)
            # 2026-10-25 fix (orphan-user leak): /cleanup_orphans only wiped
            # radcheck + users. The RADIUS group membership rows and the dead
            # eap-<id> blocks were left behind, so every orphan cleanup still
            # left litter in radusergroup and in rw-eap.conf.
            r3 = wrapped.execute(f"DELETE FROM radusergroup WHERE username IN ({ph_n})", names)
            r4 = wrapped.execute(f"DELETE FROM radreply WHERE username IN ({ph_n})", names)
        audit(
            "cleanup_orphans_done",
            ids=ids, names=names,
            radcheck_deleted=r1.rowcount, users_deleted=r2.rowcount,
        )
        # 2026-10-25: remove the dead eap-<id> blocks too -- a retired
        # identity must leave no trace in the strongSwan config.
        eap_removed = 0
        try:
            for n in names:
                if app._remove_eap_block(n):
                    eap_removed += 1
            if eap_removed:
                app.reload_charon_creds()
        except Exception as e:
            logger.warning("EAP block cleanup failed for orphans %s: %s", names, e)
        audit(
            "cleanup_orphans_eap",
            names=list(names),
            eap_blocks_removed=eap_removed,
            radusergroup_deleted=r3.rowcount,
            radreply_deleted=r4.rowcount,
        )
        await update.message.reply_text(
            f"\u2705 Cleaned {len(names)} orphan user(s):\n"
            f"- radcheck rows deleted: {r1.rowcount}\n"
            f"- users rows deleted: {r2.rowcount}\n"
            f"- radusergroup rows deleted: {r3.rowcount}\n"
            f"- radreply rows deleted: {r4.rowcount}\n"
            f"- EAP blocks removed: {eap_removed}\n"
            f"- names: {', '.join(f'`{n}`' for n in names)}",
            parse_mode=ParseMode.MARKDOWN,
        )
    except Exception as e:
        await update.message.reply_text(f"\u274c Cleanup failed (rolled back): {e}", parse_mode=ParseMode.MARKDOWN)


# ---------- /renew wizard (added 2026-11-12) ----------
# Bare /renew -> tappable client list (expired first) -> duration -> cap -> confirm.
# Mirrors the /create + /renew_orphan picker layout; distinct callback prefixes (rn*)
# and state ids 20..23 so no ConversationHandler can claim another's callbacks.
# One write path: the confirm step calls renew_customer_core().

def _rn_candidates():
    """Non-operator clients with an expiry set, expired first (HOT-244 prefix filter)."""
    import app
    import datetime as _dt
    SAST = _dt.timezone(_dt.timedelta(hours=2))
    rows = app.db_query(
        "SELECT id, name, expires_at, status FROM customers "
        "WHERE COALESCE(is_operator,0) = 0 AND expires_at IS NOT NULL "
        "ORDER BY (status = 'expired') DESC, expires_at"
    )
    out = []
    for r in rows:
        if (r["name"] or "").lower().startswith(("zun", "zunaid")):
            continue
        out.append(r)
    return out[:12]


def _rn_left(r) -> float:
    """Seconds until r['expires_at'] (UTC reading, same convention as cmd_expiry)."""
    import datetime as _dt
    exp = r["expires_at"]
    if isinstance(exp, str):
        try:
            exp = _dt.datetime.strptime(exp, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return 0.0
    if exp.tzinfo is None:
        exp = exp.replace(tzinfo=_dt.timezone.utc)
    return (exp - _dt.datetime.now(_dt.timezone.utc)).total_seconds()


def _rn_when(r) -> str:
    """Short 'when' label for a picker row."""
    left = _rn_left(r)
    if left < 0:
        return "EXPIRED %dh ago" % int(-left // 3600)
    if left < 86400:
        return "expires in %.1fh" % (left / 3600.0)
    return "expires in %.1fd" % (left / 86400.0)

def _rn_pick_text(cands):
    lines = ["*[1/4] Renew a client* -- tap one:", ""]
    for r in cands:
        left = _rn_left(r)
        if left < 0:
            flag = "\U0001f534"
        elif left < 86400:
            flag = "\U0001f7e0"
        elif left < 3 * 86400:
            flag = "\U0001f7e1"
        else:
            flag = "\U0001f7e2"
        lines.append("%s `%s` -- id=%s -- %s" % (flag, r["name"], r["id"], _rn_when(r)))
    return "\n".join(lines)


def _rn_pick_kb(cands):
    rows = [[InlineKeyboardButton(
        "%s | id=%s | %s" % (r["name"], r["id"], _rn_when(r)),
        callback_data="rn:%s" % r["id"])] for r in cands]
    rows.append([InlineKeyboardButton("Cancel", callback_data="rnx")])
    return _kb(rows)


def _rn_duration_kb():
    row1 = [InlineKeyboardButton(l, callback_data="rnd:%s" % k) for k, l in RO_DURATIONS[:4]]
    row2 = [InlineKeyboardButton(l, callback_data="rnd:%s" % k) for k, l in RO_DURATIONS[4:]]
    return _kb([row1, row2, [InlineKeyboardButton("Cancel", callback_data="rnx")]])


def _rn_cap_kb():
    row = [InlineKeyboardButton(l, callback_data="rnc:%s" % k) for k, l in CAPS]
    return _kb([row, [InlineKeyboardButton("\u2039 Back", callback_data="rnb"),
                      InlineKeyboardButton("Cancel", callback_data="rnx")]])


def _rn_confirm_kb():
    return _kb([[InlineKeyboardButton("Confirm", callback_data="rnk"),
                 InlineKeyboardButton("\u2039 Back", callback_data="rnb"),
                 InlineKeyboardButton("Cancel", callback_data="rnx")]])


def _rn_reset(context):
    for k in [k for k in context.user_data if k.startswith("rn_")]:
        context.user_data.pop(k, None)


def _rn_summary_text(context):
    days = context.user_data.get("rn_days", 30)
    cap = context.user_data.get("rn_cap", "20")
    name = context.user_data.get("rn_name", "?")
    cid = context.user_data.get("rn_cust_id")
    ident = context.user_data.get("rn_identity", "?")
    return ("*[4/4] Confirm?*\n\n"
            "Client: `%s` (id=`%s`)\n"
            "Tier: `%dday_%s` (%s)\n"
            "EAP identity: `%s` (unchanged)\n"
            "Password: kept -- no re-entry needed" % (name, cid, int(days), cap,
                                                      cap_label(cap), ident))


async def rn_client_selected(update, context):
    q = update.callback_query
    await q.answer()
    import app
    cid = int(q.data.split(":", 1)[1])
    rows = app.db_query(
        "SELECT id, name FROM customers WHERE id = ? AND COALESCE(is_operator,0) = 0", (cid,))
    if not rows:
        await _safe_edit_text(q, "Client not found.", parse_mode=ParseMode.MARKDOWN)
        _rn_reset(context)
        return ConversationHandler.END
    dev = app.db_query(
        "SELECT u.name AS eap_identity FROM devices d "
        "LEFT JOIN users u ON u.id = d.strongswan_user_id "
        "WHERE d.customer_id = ? AND d.is_active = 1 LIMIT 1", (cid,))
    context.user_data["rn_cust_id"] = cid
    context.user_data["rn_name"] = rows[0]["name"]
    context.user_data["rn_identity"] = (dev[0]["eap_identity"] if dev else "?")
    await _safe_edit_text(q, "*[2/4] Duration for `%s`*" % rows[0]["name"],
                          parse_mode=ParseMode.MARKDOWN, reply_markup=_rn_duration_kb())
    return RN_DURATION


async def rn_duration_chosen(update, context):
    q = update.callback_query
    await q.answer()
    key = q.data.split(":", 1)[1]
    days = RO_DAYS.get(key)
    if not days:
        await _safe_edit_text(q, "Unknown duration.", parse_mode=ParseMode.MARKDOWN)
        _rn_reset(context)
        return ConversationHandler.END
    context.user_data["rn_days"] = days
    await _safe_edit_text(q, "*[3/4] Data cap for `%s`*" % context.user_data.get("rn_name", "?"),
                          parse_mode=ParseMode.MARKDOWN, reply_markup=_rn_cap_kb())
    return RN_CAP


async def rn_cap_chosen(update, context):
    q = update.callback_query
    await q.answer()
    cap = q.data.split(":", 1)[1]
    if cap not in dict(CAPS):
        await _safe_edit_text(q, "Unknown cap.", parse_mode=ParseMode.MARKDOWN)
        _rn_reset(context)
        return ConversationHandler.END
    context.user_data["rn_cap"] = cap
    await _safe_edit_text(q, _rn_summary_text(context), parse_mode=ParseMode.MARKDOWN,
                          reply_markup=_rn_confirm_kb())
    return RN_CONFIRM


async def rn_back(update, context):
    q = update.callback_query
    await q.answer()
    cands = _rn_candidates()
    if not cands:
        await _safe_edit_text(q, "No clients with an expiry to renew.")
        return ConversationHandler.END
    await _safe_edit_text(q, _rn_pick_text(cands), parse_mode=ParseMode.MARKDOWN,
                          reply_markup=_rn_pick_kb(cands))
    return RN_SELECT


async def rn_confirm(update, context):
    q = update.callback_query
    await q.answer("Renewing...")
    import app
    cid = context.user_data.get("rn_cust_id")
    days = context.user_data.get("rn_days")
    cap = context.user_data.get("rn_cap")
    if not (cid and days and cap):
        await _safe_edit_text(q, "Wizard state lost -- send /renew again.")
        _rn_reset(context)
        return ConversationHandler.END
    tier_name = "%dday_%s" % (int(days), cap)
    rows = app.db_query(
        "SELECT id, name, tier_id, is_operator, status FROM customers WHERE id = ?", (cid,))
    if not rows:
        await _safe_edit_text(q, "Client not found.", parse_mode=ParseMode.MARKDOWN)
        _rn_reset(context)
        return ConversationHandler.END
    try:
        res = renew_customer_core(rows[0], tier_name)
    except RenewError as e:
        await _safe_edit_text(q, str(e.args[0]), parse_mode=ParseMode.MARKDOWN)
        _rn_reset(context)
        return ConversationHandler.END
    audit("renew", customer_id=res["customer_id"], old_tier=res["old_tier"],
          new_tier=res["new_tier"], via="wizard",
          operator=update.effective_user.username if update.effective_user else None)
    await _safe_edit_text(q, _renewed_text(res), parse_mode=ParseMode.MARKDOWN)
    _rn_reset(context)
    return ConversationHandler.END


async def rn_cancel(update, context):
    q = getattr(update, "callback_query", None)
    _rn_reset(context)
    if q:
        await q.answer()
        await _safe_edit_text(q, "Renew cancelled.")
    else:
        await update.message.reply_text("Renew cancelled.")
    return ConversationHandler.END


# ---------- /renew_orphan wizard (added 2026-11-01) ----------
# Zun msg #49731-#49733: bare /renew_orphan -> tappable orphan list ->
# duration -> cap -> speed -> confirm. The picker UI mirrors /create
# (same labels/layouts); only the callback_data prefixes differ (ro*), so the
# two ConversationHandlers can never claim each other's callbacks.
# One-shot fast path kept: /renew_orphan <id|eap_identity> <tier_name>

# State IDs deliberately offset from the /create 0..6 range.
RO_SELECT, RO_DURATION, RO_CAP, RO_SPEED, RO_CONFIRM = range(10, 15)

RO_DURATIONS = [
    ("1d_trial", "1d trial"),
    ("3d_demo", "3d demo"),
    ("7d",      "7d"),
    ("10d",     "10d"),
    ("14d",     "14d"),
    ("21d",     "21d"),
    ("30d",     "30d"),
    ("40d",     "40d"),
]
RO_DAYS = {"1d_trial": 1, "3d_demo": 3, "7d": 7, "10d": 10, "14d": 14, "21d": 21, "30d": 30, "40d": 40}


class RenewOrphanError(Exception):
    """Refusal from renew_orphan_core; .args[0] is the operator-facing message."""


def _ro_orphans():
    """Orphan users (no device row), operator identities excluded (HOT-244)."""
    import app
    rows = app.db_query(
        "SELECT u.id, u.name FROM users u "
        "LEFT JOIN devices d ON d.strongswan_user_id = u.id "
        "WHERE d.id IS NULL ORDER BY u.id"
    )
    return [r for r in rows
            if not (r["name"] or "").lower().startswith(("zun", "zunaid"))]


def _ro_pick_text(orphans):
    names = ", ".join(f"`{r['name']}`" for r in orphans)
    return (f"*Renew an orphan*\n"
            f"{len(orphans)} orphan(s) with no device:\n{names}\n\nTap one:")


def _ro_orphan_kb(orphans):
    rows = [[InlineKeyboardButton(f"{r['name']}  \u00b7  id={r['id']}",
                                  callback_data=f"ro:{r['id']}")] for r in orphans]
    rows.append([InlineKeyboardButton("Cancel", callback_data="rox")])
    return _kb(rows)


def _ro_duration_kb():
    row1 = [InlineKeyboardButton(l, callback_data=f"rod:{k}") for k, l in RO_DURATIONS[:4]]
    row2 = [InlineKeyboardButton(l, callback_data=f"rod:{k}") for k, l in RO_DURATIONS[4:]]
    return _kb([row1, row2, [InlineKeyboardButton("Cancel", callback_data="rox")]])


def _ro_cap_kb():
    row = [InlineKeyboardButton(l, callback_data=f"roc:{k}") for k, l in CAPS]
    return _kb([row, [InlineKeyboardButton("\u2039 Back", callback_data="rob"),
                      InlineKeyboardButton("Cancel", callback_data="rox")]])


def _ro_speed_kb():
    row = [InlineKeyboardButton(SPEED_PLAN_LABELS[k], callback_data=f"ros:{k}")
           for k in SPEED_PLAN_KEYS]
    return _kb([row, [InlineKeyboardButton("\u2039 Back", callback_data="rob"),
                      InlineKeyboardButton("Cancel", callback_data="rox")]])


def _ro_confirm_kb():
    return _kb([[InlineKeyboardButton("Confirm", callback_data="rok"),
                 InlineKeyboardButton("\u2039 Back", callback_data="rob"),
                 InlineKeyboardButton("Cancel", callback_data="rox")]])


def _ro_reset(context):
    for k in [k for k in context.user_data if k.startswith("ro_")]:
        context.user_data.pop(k, None)


def _ro_summary_text(context):
    import datetime as _dt
    ident = context.user_data.get("ro_identity", "?")
    cap = context.user_data.get("ro_cap", "uncap")
    speed = context.user_data.get("ro_speed", "standard")
    days = context.user_data.get("ro_days", 10)
    tier_name = context.user_data.get("ro_tier") or f"{days}day_{cap}"
    expires_at = (_dt.datetime.utcnow() + _dt.timedelta(days=int(days))).strftime("%Y-%m-%d")
    cust_name, _, device_name = ident.partition("-")
    return (f"*[4/4] Confirm?*\n\n"
            f"Orphan: `{ident}`\n"
            f"Customer: `{cust_name}`\n"
            f"Device: `{device_name}`\n"
            f"Tier: `{tier_name}` ({cap_label(cap)})\n"
            f"Speed: `{SPEED_PLAN_LABELS.get(speed, speed)}`\n"
            f"Expires: `{expires_at}`")


def _ro_creds_text(res):
    _reuse_note = ("\n\n*Password unchanged - the existing credential was kept.*"
                   if res.get("password_reused") else "")
    return (f"OK Orphan `{res['eap_identity']}` renewed (customer.id=`{res['cust_id']}`)\n"
            f"Tier: `{res['tier_name']}`\n"
            f"Device: `{res['device_name']}`\n"
            f"Expires: `{res['expires_at'] or '?'}`\n\n"
            f"! *Self-destructs in 60s*\n\n"
            f"Server: `{SITE_FQDN}`\n"
            f"EAP identity: `{res['eap_identity']}`\n"
            f"Password: `{res['password']}`\n"
            f"CA cert: https://{SITE_FQDN}/certs/strongswan-ca.crt.pem{_reuse_note}")


def _eap_secret_from_conf(conf_text: str, eap_identity: str):
    """Pull the secret out of an `eap-<identity>` block in rw-eap.conf text."""
    import re as _re
    m = _re.search(
        rf"^\s*eap-{_re.escape(eap_identity)}\s*\{{[^}}]*?secret\s*=\s*\"([^\"]+)\"",
        conf_text, _re.MULTILINE | _re.DOTALL,
    )
    return m.group(1) if m else None


def _recover_existing_credential(eap_identity: str, user_row: dict):
    """Find the identity's existing credential so a renewal need not rotate it.

    Returns {"password", "ntlm_hex", "source"} or None when nothing is recoverable.
    Sources, most trusted first:
      1. the live radcheck Cleartext-Password row (the DB of record);
      2. the live rw-eap.conf eap block secret;
      3. the newest rw-eap.conf backup that still holds the identity's eap
         block -- for a legacy orphan the expiry hard-delete removed the radcheck
         rows and the eap block, but the surviving users row still carries the
         NT hash of the password that identity was issued, so the backup secret
         can be proven to be that same password and reused.
    A candidate is accepted only when its NT hash equals the identity's
    users.password blob, so a stale or unrelated secret is never adopted.
    """
    import app
    import binascii
    import os

    candidates = []
    ct_rows = app.db_query(
        "SELECT value FROM radcheck WHERE username = ? AND attribute = 'Cleartext-Password'",
        (eap_identity,),
    )
    if ct_rows and ct_rows[0].get("value"):
        candidates.append(("radcheck", ct_rows[0]["value"]))

    try:
        live_secret = _eap_secret_from_conf(app.read_rw_eap_conf(), eap_identity)
    except Exception as ex:
        logger.warning("renew_orphan: could not read rw-eap.conf: %s", ex)
        live_secret = None
    if live_secret:
        candidates.append(("eap-block", live_secret))

    blob = user_row.get("password")
    blob_hex = binascii.hexlify(blob).decode().upper() if blob else None

    for source, secret in candidates:
        ntlm_hex = app.ntlm_hash_bytes(secret).hex().upper()
        if blob_hex and ntlm_hex != blob_hex:
            logger.warning(
                "renew_orphan: %s secret for %s does not match the users row - ignoring",
                source, eap_identity)
            continue
        return {"password": secret, "ntlm_hex": ntlm_hex, "source": source}

    # Legacy orphan: the cleartext survives only in a rw-eap.conf backup.
    if blob_hex:
        try:
            names = [n for n in os.listdir(app.BACKUP_DIR) if n.startswith("rw-eap.conf")]
            names.sort(key=lambda n: os.path.getmtime(os.path.join(app.BACKUP_DIR, n)),
                       reverse=True)
        except Exception as ex:
            logger.warning("renew_orphan: cannot list %s: %s", app.BACKUP_DIR, ex)
            return None
        for name in names:
            path = os.path.join(app.BACKUP_DIR, name)
            try:
                with open(path, "r", errors="ignore") as fh:
                    secret = _eap_secret_from_conf(fh.read(), eap_identity)
            except Exception:
                continue
            if not secret:
                continue
            ntlm_hex = app.ntlm_hash_bytes(secret).hex().upper()
            if ntlm_hex != blob_hex:
                continue
            return {"password": secret, "ntlm_hex": ntlm_hex, "source": "backup:" + name}
    return None


def renew_orphan_core(eap_identity: str, tier_name: str, speed_key: str = "standard") -> dict:
    """Validate + execute an orphan renewal (shared by the command and the wizard).

    Raises RenewOrphanError with the operator-facing message on any refusal.
    Same DB/EAP work as the original cmd_renew_orphan body; bandwidth now comes
    from the speed plan instead of a hard-coded 20/20.
    """
    import app
    import re as _re
    from datetime import datetime, timedelta

    if "-" not in eap_identity:
        raise RenewOrphanError(
            f"EAP identity `{eap_identity}` has no `-`. Cannot parse customer/device names.")
    cust_name, device_name = eap_identity.split("-", 1)

    if eap_identity.lower().startswith(("zun", "zunaid")):
        raise RenewOrphanError(
            f"REFUSED: `{eap_identity}` matches an operator prefix (HOT-244).")

    user = app.db_query("SELECT id, name, password FROM users WHERE name = ?", (eap_identity,))
    if not user:
        raise RenewOrphanError(
            f"No users row for `{eap_identity}`. Run `/orphans` to see the audit.\n"
            f"(If already nuked, restore from `/var/backups/orphan-nuke-*.sql` first.)")
    user_row = user[0]

    dev = app.db_query("SELECT id FROM devices WHERE strongswan_user_id = ?", (user_row["id"],))
    if dev:
        raise RenewOrphanError(
            f"`{eap_identity}` already has a device (not an orphan). Use `/renew` to renew the customer.")

    tier = app.db_query("SELECT id, duration_days, is_active FROM tiers WHERE name = ?", (tier_name,))
    if not tier:
        valid = app.db_query(
            "SELECT name FROM tiers WHERE is_active = 1 ORDER BY duration_days, name")
        tlist = ", ".join(f"`{r['name']}`" for r in valid) if valid else "(none)"
        raise RenewOrphanError(f"Tier `{tier_name}` does not exist.\nValid tiers: {tlist}")
    if not tier[0].get("is_active"):
        raise RenewOrphanError(f"Tier `{tier_name}` is archived.")
    tier_id = tier[0]["id"]
    duration_days = tier[0].get("duration_days")

    if app.db_query("SELECT id FROM customers WHERE name = ?", (cust_name,)):
        raise RenewOrphanError(
            f"Customer `{cust_name}` already exists. Cannot renew an orphan into a taken name.")

    try:
        from app import resolve_bandwidth
        down_mbps, up_mbps = resolve_bandwidth(speed_key, None, None)
    except Exception:
        down_mbps, up_mbps = 20, 20

    reused = _recover_existing_credential(eap_identity, user_row)
    if reused:
        password = reused["password"]
        ntlm_hex = reused["ntlm_hex"]
        logger.info("renew_orphan: keeping existing credential for %s (from %s)",
                    eap_identity, reused["source"])
    else:
        password = app.secrets.token_urlsafe(16)
        ntlm_hex = app.ntlm_hash_bytes(password).hex().upper()
    now = int(app.time.time())
    expires_at = None
    if duration_days is not None:
        expires_at = (datetime.utcnow() + timedelta(days=int(duration_days))).strftime("%Y-%m-%d %H:%M:%S")

    with app.portal_auth._engine().begin() as conn:
        wrapped = app.portal_auth._Conn(conn)
        wrapped.execute(
            "INSERT INTO customers (name, display_name, is_operator, is_active, "
            "data_used_bytes, expires_at, tier_id, status, max_devices, "
            "bandwidth_down_mbps, bandwidth_up_mbps, created_at, updated_at, notes, email) "
            "VALUES (?, ?, 0, 1, 0, ?, ?, 'active', 1, ?, ?, ?, ?, '', '')",
            (cust_name, cust_name, expires_at, tier_id, int(down_mbps), int(up_mbps), now, now),
        )
        cust_id = wrapped.execute("SELECT id FROM customers WHERE name = ?", (cust_name,)).fetchone()["id"]
        if reused:
            # Keep the users row (and its id) so nothing referencing it breaks.
            wrapped.execute(
                "UPDATE users SET password = UNHEX(?) WHERE id = ?",
                (ntlm_hex, user_row["id"]),
            )
            user_id = user_row["id"]
        else:
            wrapped.execute("DELETE FROM users WHERE id = ?", (user_row["id"],))
            wrapped.execute(
                "INSERT INTO users (name, password) VALUES (?, UNHEX(?))",
                (eap_identity, ntlm_hex),
            )
            user_id = wrapped.execute("SELECT id FROM users WHERE name = ?", (eap_identity,)).fetchone()["id"]
        wrapped.execute(
            "INSERT INTO devices (customer_id, strongswan_user_id, device_name, is_active, "
            "created_at, updated_at, device_type) "
            "VALUES (?, ?, ?, 1, ?, ?, 'OTHER')",
            (int(cust_id), int(user_id), device_name, now, now),
        )
        wrapped.execute("UPDATE customers SET user_id = ? WHERE id = ?", (int(user_id), int(cust_id)))
        if reused:
            # Re-assert only the two credential attributes; leave the
            # Expiration row and anything else untouched.
            for _attr, _val in (("Cleartext-Password", password), ("NT-Password", ntlm_hex)):
                wrapped.execute(
                    "DELETE FROM radcheck WHERE username = ? AND attribute = ?",
                    (eap_identity, _attr),
                )
                wrapped.execute(
                    "INSERT INTO radcheck (username, attribute, op, value) VALUES "
                    "(?, ?, ':=', ?)",
                    (eap_identity, _attr, _val),
                )
        else:
            wrapped.execute("DELETE FROM radcheck WHERE username = ?", (eap_identity,))
            wrapped.execute(
                "INSERT INTO radcheck (username, attribute, op, value) VALUES "
                "(?, 'Cleartext-Password', ':=', ?)",
                (eap_identity, password),
            )
            wrapped.execute(
                "INSERT INTO radcheck (username, attribute, op, value) VALUES "
                "(?, 'NT-Password', ':=', ?)",
                (eap_identity, ntlm_hex),
            )
        wrapped.execute(
            "INSERT INTO radusergroup (username, groupname, priority) VALUES (?, 'default', 1)",
            (eap_identity,),
        )

    try:
        conf = app.read_rw_eap_conf()
        block_pat = _re.compile(
            rf"\n?\s*eap-{_re.escape(eap_identity)}\s*\{{[^{{}}]*?\}}\n?",
            _re.DOTALL,
        )
        conf = block_pat.sub("", conf, count=1)
        app.write_rw_eap_conf(conf)
    except Exception as ex:
        logger.warning(f"renew_orphan: pre-clean eap block failed for {eap_identity}: {ex}")
    app.append_eap_block(eap_identity, password)
    app.reload_charon_creds()

    return {
        "cust_id": cust_id,
        "eap_identity": eap_identity,
        "device_name": device_name,
        "password": password,
        "password_reused": bool(reused),
        "credential_source": reused["source"] if reused else "new",
        "expires_at": expires_at,
        "tier_name": tier_name,
        "down_mbps": int(down_mbps),
        "up_mbps": int(up_mbps),
    }


async def cmd_renew_orphan(update, context):
    """/renew_orphan -- tappable orphan wizard, or one-shot <id|eap_identity> <tier_name>.

    Bare -> tap an orphan -> duration -> cap -> speed -> confirm.
    Args -> fast path: /renew_orphan 280 7day_10  (users.id OR the EAP identity).
    """
    args = context.args or []

    # ---- one-shot fast path ----
    if args:
        if len(args) < 2:
            await update.message.reply_text(
                "Usage: `/renew_orphan <id|eap_identity> <tier_name>`\n"
                "Or bare `/renew_orphan` for the tappable wizard.",
                parse_mode=ParseMode.MARKDOWN)
            return ConversationHandler.END
        ident, tier_name = args[0], args[1]
        audit("renew_orphan", args=list(args))
        import app
        if ident.isdigit():
            rows = app.db_query("SELECT id, name FROM users WHERE id = ?", (int(ident),))
            if not rows:
                await update.message.reply_text(
                    f"\u274c No users row with id `{ident}`. Run `/orphans` to see the audit.",
                    parse_mode=ParseMode.MARKDOWN)
                return ConversationHandler.END
            ident = rows[0]["name"]
        try:
            res = renew_orphan_core(ident, tier_name)
        except RenewOrphanError as e:
            await update.message.reply_text(f"\u274c {e}", parse_mode=ParseMode.MARKDOWN)
            return ConversationHandler.END
        except Exception as e:
            logger.exception("renew_orphan one-shot failed: %s", e)
            await update.message.reply_text(
                f"\u274c Renew orphan failed: {_md(e)}", parse_mode=ParseMode.MARKDOWN)
            return ConversationHandler.END
        msg = await update.message.reply_text(_ro_creds_text(res), parse_mode=ParseMode.MARKDOWN)
        if msg is not None:
            schedule_delete(context, update.effective_chat.id, msg.message_id, 60)
        return ConversationHandler.END

    # ---- wizard entry ----
    _ro_reset(context)
    audit("renew_orphan_wizard")
    orphans = _ro_orphans()
    if not orphans:
        await update.message.reply_text("\u2705 No orphans to renew.")
        return ConversationHandler.END
    await update.message.reply_text(_ro_pick_text(orphans), reply_markup=_ro_orphan_kb(orphans))
    return RO_SELECT


async def ro_orphan_selected(update, context):
    """[1] orphan tapped -> duration picker."""
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    import app
    oid = int(q.data.split(":", 1)[1])
    rows = app.db_query("SELECT id, name FROM users WHERE id = ?", (oid,))
    if not rows:
        await _safe_edit_text(q, "\u274c That orphan is gone. Re-run `/renew_orphan`.")
        return ConversationHandler.END
    ident = rows[0]["name"]
    if "-" not in ident:
        await _safe_edit_text(
            q, f"\u274c EAP identity `{ident}` has no `-`. Cannot parse customer/device names.")
        return ConversationHandler.END
    context.user_data["ro_identity"] = ident
    context.user_data["ro_orphan_id"] = oid
    await _safe_edit_text(
        q, f"[1/4] *How long until expiry?*\nOrphan: `{ident}`",
        reply_markup=_ro_duration_kb())
    return RO_DURATION


async def ro_duration_chosen(update, context):
    """[2] duration chosen -> cap picker."""
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    if q.data == "rob":
        orphans = _ro_orphans()
        await _safe_edit_text(q, _ro_pick_text(orphans), reply_markup=_ro_orphan_kb(orphans))
        return RO_SELECT
    key = q.data.split(":", 1)[1]
    context.user_data["ro_duration"] = key
    context.user_data["ro_days"] = RO_DAYS.get(key, 10)
    await _safe_edit_text(
        q, f"[2/4] *Data cap?*\nDuration: `{key}`", reply_markup=_ro_cap_kb())
    return RO_CAP


async def ro_cap_chosen(update, context):
    """[3] cap chosen -> speed picker."""
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    if q.data == "rob":
        await _safe_edit_text(
            q, f"[1/4] *How long until expiry?*\nOrphan: `{context.user_data.get('ro_identity','')}`",
            reply_markup=_ro_duration_kb())
        return RO_DURATION
    cap = q.data.split(":", 1)[1]
    context.user_data["ro_cap"] = cap
    await _safe_edit_text(
        q,
        f"[3/4] *Speed plan?*\nDuration: `{context.user_data.get('ro_duration','')}` - "
        f"Cap: `{cap_label(cap)}`",
        reply_markup=_ro_speed_kb())
    return RO_SPEED


async def ro_speed_chosen(update, context):
    """[4] speed chosen -> confirm summary."""
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    if q.data == "rob":
        await _safe_edit_text(
            q,
            f"[2/4] *Data cap?*\nDuration: `{context.user_data.get('ro_duration','')}`",
            reply_markup=_ro_cap_kb())
        return RO_CAP
    key = q.data.split(":", 1)[1]
    context.user_data["ro_speed"] = key
    days = context.user_data.get("ro_days", 10)
    cap = context.user_data.get("ro_cap", "uncap")
    context.user_data["ro_tier"] = f"{days}day_{cap}"
    await _safe_edit_text(q, _ro_summary_text(context),
                          reply_markup=_ro_confirm_kb(), parse_mode=ParseMode.MARKDOWN)
    return RO_CONFIRM


async def ro_confirm(update, context):
    """[5] Confirm -> run the renewal, send the self-destructing creds card."""
    q = update.callback_query
    try:
        await q.answer()
    except Exception:
        pass
    if q.data == "rob":
        await _safe_edit_text(
            q,
            f"[3/4] *Speed plan?*\nDuration: `{context.user_data.get('ro_duration','')}` - "
            f"Cap: `{cap_label(context.user_data.get('ro_cap','uncap'))}`",
            reply_markup=_ro_speed_kb())
        return RO_SPEED
    ident = context.user_data.get("ro_identity")
    tier = context.user_data.get("ro_tier")
    speed = context.user_data.get("ro_speed", "standard")
    try:
        res = renew_orphan_core(ident, tier, speed)
    except RenewOrphanError as e:
        _ro_reset(context)
        await _safe_edit_text(q, f"\u274c {e}")
        return ConversationHandler.END
    except Exception as e:
        logger.exception("renew_orphan wizard failed: %s", e)
        _ro_reset(context)
        await _safe_edit_text(q, f"\u274c Renew orphan failed: {_md(e)}")
        return ConversationHandler.END
    msg = await _safe_edit_text(q, _ro_creds_text(res), parse_mode=ParseMode.MARKDOWN)
    if msg is not None:
        schedule_delete(context, update.effective_chat.id, msg.message_id, 60)
    _ro_reset(context)
    return ConversationHandler.END


async def ro_cancel(update, context):
    """/cancel or Cancel at any wizard state."""
    _ro_reset(context)
    if getattr(update, "callback_query", None) is not None:
        q = update.callback_query
        try:
            await q.answer()
        except Exception:
            pass
        await _safe_edit_text(q, "Cancelled.")
    elif update.message is not None:
        await update.message.reply_text("Cancelled.")
    return ConversationHandler.END



async def cmd_expiry(update, context):
    """List customers by time-based expiry, with created/expiry/duration.

    Cut-off on this platform is TIME-based (customers.expires_at), NOT a data
    cap -- see quota-monitor._kill_expired_customers (TKT-011 v2.0). Optional
    arg: /expiry <days> to show only customers expiring within N days;
    /expiry all shows everything. The default view hides customers that
    expired more than 7 days ago to keep the list short.
    """
    audit("expiry")
    import app
    from datetime import datetime, timezone, timedelta
    SAST = timezone(timedelta(hours=2))

    args = context.args or []
    within_days = None
    show_all = bool(args) and str(args[0]).lower() in ("all", "-a")
    if args and not show_all:
        try:
            within_days = int(args[0])
        except (TypeError, ValueError):
            await update.message.reply_text("Usage: `/expiry [days|all]`", parse_mode=ParseMode.MARKDOWN)
            return

    rows = app.db_query(
        "SELECT c.id, c.name, c.display_name, c.expires_at, c.created_at, t.duration_days "
        "FROM customers c LEFT JOIN tiers t ON t.id = c.tier_id "
        "WHERE c.expires_at IS NOT NULL AND COALESCE(c.is_operator, 0) = 0 "
        "ORDER BY c.expires_at"
    )
    if not rows:
        await update.message.reply_text("No customers with an expiry set.")
        return

    now = datetime.now(timezone.utc)
    lines = ["*Expiry Watch* -- cut-off is by date/time (`expires_at`), not data", ""]
    shown = 0
    hidden_old = 0  # expired >7d ago, hidden from the default view
    for r in rows:
        exp = r["expires_at"]
        if isinstance(exp, str):
            exp_dt = datetime.strptime(exp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        else:
            exp_dt = exp.replace(tzinfo=timezone.utc) if exp.tzinfo is None else exp
        secs = (exp_dt - now).total_seconds()
        if within_days is not None and secs > within_days * 86400:
            continue
        if within_days is None and not show_all and secs < -7 * 86400:
            hidden_old += 1
            continue
        if secs < 0:
            flag, rel = "🔴", f"left EXPIRED {-secs / 3600:.0f}h ago"
        elif secs < 86400:
            flag, rel = "🟠", f"left {secs / 3600:.1f}h"
        elif secs < 3 * 86400:
            flag, rel = "🟡", f"left {secs / 86400:.1f}d"
        else:
            flag, rel = "🟢", f"left {secs / 86400:.1f}d"

        created_at = r.get("created_at")
        if created_at:
            created_dt = datetime.fromtimestamp(int(created_at), tz=timezone.utc)
            created_str = created_dt.astimezone(SAST).strftime("%Y-%m-%d")
        else:
            created_str = "?"
        dur = r.get("duration_days")
        if dur:
            got = f"{int(dur)}d"
        elif created_at:
            got = f"{(exp_dt - created_dt).total_seconds() / 86400:.1f}d"
        else:
            got = "?"
        exp_sast = exp_dt.astimezone(SAST)
        extra = ""
        if r.get("display_name") and r["display_name"] != r["name"]:
            extra = f" ({_md(r['display_name'])})"
        lines.append(f"{flag} `{r['id']}` `{r['name']}` -- got {got}{extra}")
        lines.append(
            f"   created {created_str} · expires {exp_sast.strftime('%Y-%m-%d %H:%M')} SAST · {rel}"
        )
        shown += 1
    if not shown:
        if hidden_old:
            await update.message.reply_text(
                f"No active customers -- {hidden_old} expired over 7d ago are hidden. `/expiry all` shows them.",
                parse_mode=ParseMode.MARKDOWN)
            return
        await update.message.reply_text(f"No customers expiring within {within_days} day(s).", parse_mode=ParseMode.MARKDOWN)
        return
    lines.append("")
    if hidden_old:
        lines.append(f"... {hidden_old} expired over 7d ago hidden -- `/expiry all`")
    lines.append(f"Showing {shown} of {len(rows)}")
    await safe_md_send(update.message, "\n".join(lines))


async def cmd_health(update, context):
    """One-shot infra health: portal/poller/quota services, strongswan container,
    disk, TLS cert days-left, charon + DB."""
    audit("health")
    import app, shutil
    from datetime import datetime, timezone

    def _run(args):
        try:
            r = subprocess.run(args, capture_output=True, text=True, timeout=6)
            return (r.stdout or "").strip()
        except Exception:
            return ""

    health = app.health()
    du = shutil.disk_usage("/")
    pct = du.used / du.total * 100.0

    cert_days = None
    try:
        out = _run(["openssl", "x509", "-enddate", "-noout", "-in",
                    f"/etc/letsencrypt/live/{SITE_FQDN}/fullchain.pem"])
        ds = out.split("=", 1)[1]
        cert_exp = datetime.strptime(ds, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=timezone.utc)
        cert_days = (cert_exp - datetime.now(timezone.utc)).days
    except Exception:
        cert_days = None
    if cert_days is None:
        cert_str, cert_ok = "?", False
    else:
        cert_str, cert_ok = f"{cert_days}d", cert_days > 7

    sw = _run(["docker", "inspect", "-f",
               "{{.State.Status}}{{if .State.Health}}/{{.State.Health.Status}}{{end}}",
               "strongswan"]) or "?"

    services = ["vpn-portal", "bot-polling", "quota-monitor", "bandwidth-monitor",
                "strongswan-watchdog", "strongswan_exporter"]

    def mark(ok):
        return "🟢" if ok else "🔴"

    lines = ["*Health*", ""]
    lines.append(f"{mark(bool(health.get('charon_ok')))} charon `{health.get('charon_ok')}` · "
                 f"{mark(bool(health.get('db_ok')))} db `{health.get('db_ok')}` · "
                 f"customers `{health.get('db_customers')}`")
    lines.append(f"{mark(sw.startswith('running'))} strongswan container: `{sw}`")
    for s in services:
        st = _run(["systemctl", "is-active", s]) or "unknown"
        lines.append(f"{mark(st == 'active')} `{s}`: {st}")
    lines.append(f"{mark(pct < 85)} disk /: `{pct:.0f}%` ({du.used / 1e9:.1f}/{du.total / 1e9:.1f} GB)")
    lines.append(f"{mark(cert_ok)} TLS myvpn: `{cert_str}` left")
    await safe_md_send(update.message, "\n".join(lines))


async def cmd_usage(update, context):
    """View-only data usage. No data cap on this platform (cut-off is
    time-based via expires_at) -- these figures are informational only."""
    audit("usage")
    import app

    def fmt(b):
        b = int(b or 0)
        for u in ("B", "KB", "MB", "GB", "TB"):
            if b < 1024:
                return f"{b:.1f} {u}"
            b /= 1024
        return f"{b:.1f} PB"

    if context.args:
        arg = context.args[0].strip()
        cid = int(arg) if arg.isdigit() else -1
        rows = app.db_query(
            "SELECT id, name, display_name, data_used_bytes "
            "FROM customers WHERE (name = ? OR id = ?) AND COALESCE(is_operator, 0) = 0",
            (arg, cid),
        )
        if not rows:
            await update.message.reply_text(f"No customer `{_md(arg)}`.", parse_mode=ParseMode.MARKDOWN)
            return
        r = rows[0]
        text = (f"*Usage* -- `{r['name']}` (id `{r['id']}`)\n"
                f"used: `{fmt(r['data_used_bytes'])}`\n\n"
                f"_view-only; cut-off is by expiry date/time, not a data cap_")
        await safe_md_send(update.message, text)
        return

    rows = app.db_query(
        "SELECT name, data_used_bytes FROM customers "
        "WHERE COALESCE(is_operator, 0) = 0 ORDER BY data_used_bytes DESC LIMIT 12"
    )
    lines = ["*Usage* (top by data used since last reset)", ""]
    for i, r in enumerate(rows, 1):
        lines.append(f"{i}. `{r['name']}` -- {fmt(r['data_used_bytes'])}")
    lines.append("")
    lines.append("_view-only; no data cap (cut-off is by expiry date/time)_")
    await safe_md_send(update.message, "\n".join(lines))


async def cmd_audit(update, context):
    """Tail the portal audit_log."""
    audit("audit")
    import app
    from datetime import datetime, timezone, timedelta
    SAST = timezone(timedelta(hours=2))
    n = 15
    if context.args:
        try:
            n = max(1, min(50, int(context.args[0])))
        except (TypeError, ValueError):
            pass
    rows = app.db_query(
        "SELECT actor, action, target_type, target_id, created_at "
        "FROM audit_log ORDER BY id DESC LIMIT ?", (n,)
    )
    if not rows:
        await update.message.reply_text("audit_log empty.")
        return
    lines = [f"*Audit* (last {len(rows)})", ""]
    for r in rows:
        ts = datetime.fromtimestamp(int(r["created_at"]), tz=timezone.utc).astimezone(SAST).strftime("%d %b %H:%M")
        tgt = f" -> {r['target_type']}:{r.get('target_id')}" if r.get("target_type") else ""
        lines.append(f"`{ts}` {_md(r['actor'])} · {_md(r['action'])}{tgt}")
    await safe_md_send(update.message, "\n".join(lines))


# ---------- Bot Commands (single source of truth) ----------
#
# One list drives BOTH the CommandHandler registration (in build_application)
# and the BotFather menu push (in _post_init_register_commands). To add a
# new /command: add one row here, restart the bot, done. Don't register
# commands anywhere else -- keep this list the only registration table.
# ================= Customer payments (RECORDS ONLY — no behaviour change) =================
# Append-only log kept purely for records. Nothing here touches expiry, RADIUS, charon or
# the tunnel; the only external read is customers(name/display_name) and tiers(price hint).
PD_SELECT, PD_TIER, PD_AMOUNT, PD_CUR, PD_CONFIRM, PD_TYPE = range(30, 36)

# Pay-type buttons for the /paid wizard (stored verbatim in customer_payments.method).
PD_TYPES = ["Cash", "EFT", "Card", "PayPal", "Debit order", "Other"]
FZ_PICK, FZ_DUR, FZ_CONFIRM, UFZ_PICK, UFZ_CONFIRM = range(40, 45)

# Duration buttons offered by the /freeze wizard (label, minutes).
FZ_DURATIONS = [("1 hour", 60), ("6 hours", 360), ("24 hours", 1440), ("7 days", 10080), ("30 days", 43200)]

PAY_CURRENCIES = [
    ("ZAR", "Rand (R)"),
    ("EUR", "Euro (EUR)"),
    ("AOA", "Kwanza (Kz)"),
    ("USD", "Dollar ($)"),
]
PAY_CURRENCY_SYMBOL = {"ZAR": "R", "EUR": "EUR ", "AOA": "Kz", "USD": "$"}

PAYMENTS_DDL = (
    "CREATE TABLE IF NOT EXISTS customer_payments ("
    "id INT AUTO_INCREMENT PRIMARY KEY,"
    "customer_id INT NULL,"
    "customer_name VARCHAR(128) NOT NULL,"
    "tier_name VARCHAR(64) NULL,"
    "paid_date DATE NOT NULL,"
    "amount DECIMAL(12,2) NOT NULL DEFAULT 0,"
    "currency VARCHAR(8) NOT NULL DEFAULT 'ZAR',"
    "method VARCHAR(32) NULL,"
    "reference VARCHAR(128) NULL,"
    "invoice_no VARCHAR(24) NULL,"
    "period VARCHAR(64) NULL,"
    "period_start DATE NULL,"
    "period_end DATE NULL,"
    "external_id VARCHAR(64) NULL,"
    "note VARCHAR(255) NULL,"
    "kind VARCHAR(12) NOT NULL DEFAULT 'PAYMENT',"
    "void_of INT NULL,"
    "recorded_by VARCHAR(128) NULL,"
    "recorded_at DATETIME NOT NULL,"
    "INDEX ix_cp_customer (customer_id),"
    "INDEX ix_cp_name (customer_name),"
    "INDEX ix_cp_date (paid_date),"
    "UNIQUE INDEX ux_cp_invoice (invoice_no)"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
)
PAYMENTS_ALTERS = [
    "ALTER TABLE customer_payments ADD COLUMN IF NOT EXISTS currency VARCHAR(8) NULL",
    "ALTER TABLE customer_payments ADD COLUMN IF NOT EXISTS tier_name VARCHAR(64) NULL",
    "ALTER TABLE customer_payments ADD COLUMN IF NOT EXISTS invoice_no VARCHAR(24) NULL",
    "ALTER TABLE customer_payments ADD COLUMN IF NOT EXISTS period_start DATE NULL",
    "ALTER TABLE customer_payments ADD COLUMN IF NOT EXISTS period_end DATE NULL",
    "ALTER TABLE customer_payments ADD COLUMN IF NOT EXISTS external_id VARCHAR(64) NULL",
    "ALTER TABLE customer_payments ADD UNIQUE INDEX IF NOT EXISTS ux_cp_invoice (invoice_no)",
]

INVOICE_SEQ_DDL = (
    "CREATE TABLE IF NOT EXISTS invoice_seq ("
    "yr INT NOT NULL PRIMARY KEY,"
    "last_no INT NOT NULL DEFAULT 0"
    ") ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"
)


def ensure_invoice_seq() -> None:
    """Create the per-year invoice counter table. Additive only; never raises."""
    import app
    try:
        app.db_exec(INVOICE_SEQ_DDL)
    except Exception as e:
        print("ensure_invoice_seq failed:", e)


def _next_invoice_no() -> str:
    """Atomic per-year sequential invoice number: DAT-YYYY-NNNN.

    INSERT .. ON DUPLICATE KEY UPDATE means concurrent writers each get a
    distinct number without an application-level lock.
    """
    import app
    yr = datetime.now(timezone.utc).year
    app.db_exec("INSERT INTO invoice_seq (yr, last_no) VALUES (?, 1) "
                "ON DUPLICATE KEY UPDATE last_no = last_no + 1", (yr,))
    r = app.db_query("SELECT last_no FROM invoice_seq WHERE yr = ?", (yr,))
    n = int(r[0]["last_no"]) if r else 1
    return "DAT-%d-%04d" % (yr, n)


def ensure_payments_table() -> None:
    """Create/upgrade the payments log table. Additive only; never raises into startup."""
    import app
    try:
        app.db_exec(PAYMENTS_DDL)
        for stmt in PAYMENTS_ALTERS:
            try:
                app.db_exec(stmt)
            except Exception:
                pass
    except Exception as e:
        print("ensure_payments_table failed:", e)


def _money(amount, currency):
    cur = (currency or "").upper()
    sym = PAY_CURRENCY_SYMBOL.get(cur)
    if sym:
        return "%s%.2f" % (sym, float(amount))
    return "%.2f %s" % (float(amount), currency or "")


def _resolve_customer(arg):
    """(customer_id, display_name) for a customer by id or name; (None, arg) if unknown."""
    import app
    arg = (arg or "").strip()
    if not arg:
        return (None, "")
    if arg.lstrip("-").isdigit():
        r = app.db_query("SELECT id, name, display_name FROM customers WHERE id = ?", (int(arg),))
    else:
        r = app.db_query("SELECT id, name, display_name FROM customers WHERE name = ? OR display_name = ? LIMIT 1", (arg, arg))
    if not r:
        return (None, arg)
    ch = r[0]
    return (ch["id"], (ch.get("display_name") or ch["name"]))


def _insert_payment(cid, name, amount, currency, tier_name, method, ref, update,
                    note="", paid_date=None, period_start=None, period_end=None):
    """Append a PAYMENT row and assign a sequential invoice number. Returns (id, invoice_no)."""
    import app
    inv = _next_invoice_no()
    app.db_exec(
        "INSERT INTO customer_payments (customer_id, customer_name, tier_name, paid_date, amount, currency, method, reference, invoice_no, period_start, period_end, note, kind, recorded_by, recorded_at) "
        "VALUES (?,?,?,COALESCE(?,CURDATE()),?,?,?,?,?,?,?,?, 'PAYMENT', ?, NOW())",
        (cid, name, tier_name, paid_date, float(amount), (currency or "ZAR").upper(), method, ref,
         inv, period_start, period_end, note,
         str(update.effective_user.id) if update.effective_user else ""))
    r = app.db_query("SELECT id FROM customer_payments WHERE invoice_no = ? LIMIT 1", (inv,))
    return (r[0]["id"] if r else "?"), inv


def _pd_customers():
    import app
    return app.db_query("SELECT id, name, display_name FROM customers WHERE COALESCE(is_operator,0)=0 ORDER BY name LIMIT 60")


def _pd_tiers():
    import app
    return app.db_query("SELECT id, name, display_name, duration_days, price_zar FROM tiers WHERE is_active = 1 ORDER BY duration_days, name LIMIT 40")


def _pd_reset(context):
    for k in [k for k in context.user_data if k.startswith("pd_")]:
        context.user_data.pop(k, None)


def _pd_pick_text(custs):
    return "*[1/6] Record a payment* — tap the client:\n\n" + "\n".join(
        "%d. `%s`" % (i + 1, (c.get("display_name") or c["name"])) for i, c in enumerate(custs[:40]))


def _pd_pick_kb(custs):
    rows = [[InlineKeyboardButton((c.get("display_name") or c["name"]), callback_data="pd:%s" % c["id"])] for c in custs]
    rows.append([InlineKeyboardButton("Cancel", callback_data="pdx")])
    return _kb(rows)


def _pd_tier_kb(tiers):
    rows = []
    for t in tiers:
        lbl = t.get("display_name") or t["name"]
        if t.get("duration_days"):
            lbl = "%s (%sd)" % (lbl, t["duration_days"])
        if t.get("price_zar"):
            lbl += " R%s" % t["price_zar"]
        rows.append([InlineKeyboardButton(lbl, callback_data="pdt:%s" % t["id"])])
    rows.append([InlineKeyboardButton("No tier", callback_data="pdt:0"),
                 InlineKeyboardButton("Cancel", callback_data="pdx")])
    return _kb(rows)


def _pd_cur_kb():
    rows = [[InlineKeyboardButton(lbl, callback_data="pdc:%s" % code) for code, lbl in PAY_CURRENCIES]]
    rows.append([InlineKeyboardButton("\u2039 Back", callback_data="pdb"),
                 InlineKeyboardButton("Cancel", callback_data="pdx")])
    return _kb(rows)


def _pd_confirm_kb():
    return _kb([[InlineKeyboardButton("Confirm", callback_data="pdk"),
                 InlineKeyboardButton("\u2039 Back", callback_data="pdb"),
                 InlineKeyboardButton("Cancel", callback_data="pdx")]])


def _pd_summary(context):
    return ("*[6/6] Confirm?*\n\n"
            "Client: `%s` (id=`%s`)\n"
            "Tier: `%s`\n"
            "Amount: `%s`\n"
            "Method/ref: `%s`" % (
                context.user_data.get("pd_name", "?"),
                context.user_data.get("pd_cid", "?"),
                context.user_data.get("pd_tiername") or "\u2014",
                _money(context.user_data.get("pd_amount", 0), context.user_data.get("pd_cur")),
                context.user_data.get("pd_method") or "\u2014"))


async def cmd_paid(update, context):
    """/paid -> wizard (customer, tier, amount, currency). One-shot: /paid <client> <amount> [CUR] [method] [ref]."""
    audit("paid")
    a = context.args or []
    if a:
        if len(a) < 2:
            await update.message.reply_text(
                "Usage: `/paid <client> <amount> [currency] [method] [ref] [date YYYY-MM-DD]`\n"
                "Or send a bare `/paid` for the wizard.", parse_mode=ParseMode.MARKDOWN)
            return ConversationHandler.END
        try:
            amount = float(a[1].replace(",", ""))
        except ValueError:
            await update.message.reply_text("Amount must be a number, e.g. /paid jane 250 ZAR")
            return ConversationHandler.END
        currency = a[2].upper() if len(a) > 2 else "ZAR"
        method = a[3] if len(a) > 3 else None
        ref = a[4] if len(a) > 4 else None
        paid_date = a[5] if len(a) > 5 else None
        cid, name = _resolve_customer(a[0])
        pid, inv = _insert_payment(cid, name, amount, currency, None, method, ref, update,
                                   paid_date=paid_date)
        extra = (" \u00b7 " + method) if method else ""
        await update.message.reply_text(
            "Recorded %s (#%s): %s %s%s\nrecords only \u2014 nothing else changed" % (inv, pid, name, _money(amount, currency), extra))
        return ConversationHandler.END
    custs = _pd_customers()
    if not custs:
        await update.message.reply_text("No customers found.")
        return ConversationHandler.END
    _pd_reset(context)
    await update.message.reply_text(_pd_pick_text(custs), parse_mode=ParseMode.MARKDOWN,
                                    reply_markup=_pd_pick_kb(custs))
    return PD_SELECT


async def pd_client_selected(update, context):
    q = update.callback_query
    await q.answer()
    import app
    cid = int(q.data.split(":", 1)[1])
    rows = app.db_query("SELECT id, name, display_name FROM customers WHERE id = ?", (cid,))
    if not rows:
        await _safe_edit_text(q, "Client not found."); _pd_reset(context)
        return ConversationHandler.END
    context.user_data["pd_cid"] = cid
    context.user_data["pd_name"] = rows[0].get("display_name") or rows[0]["name"]
    tiers = _pd_tiers()
    await _safe_edit_text(q, "*[2/6] Tier for `%s`* \u2014 tap one:" % context.user_data["pd_name"],
                          parse_mode=ParseMode.MARKDOWN, reply_markup=_pd_tier_kb(tiers))
    return PD_TIER


async def pd_tier_chosen(update, context):
    q = update.callback_query
    await q.answer()
    tid = int(q.data.split(":", 1)[1])
    tier_name = None
    if tid:
        import app
        r = app.db_query("SELECT name, display_name, price_zar FROM tiers WHERE id = ?", (tid,))
        if r:
            tier_name = r[0]["name"]
            context.user_data["pd_tierprice"] = r[0].get("price_zar")
            context.user_data["pd_tierlabel"] = r[0].get("display_name") or r[0]["name"]
    context.user_data["pd_tiername"] = tier_name
    hint = (" (tier price R%s)" % context.user_data["pd_tierprice"]) if context.user_data.get("pd_tierprice") else ""
    await _safe_edit_text(q, "*[3/6] Amount paid for `%s`*%s\nType the amount, e.g. `250`." % (
        context.user_data.get("pd_name", "?"), hint), parse_mode=ParseMode.MARKDOWN)
    return PD_AMOUNT


def _pd_type_kb():
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data="pdy:%d" % i)]
                                 for i, label in enumerate(PD_TYPES)])


async def pd_amount_entered(update, context):
    raw = (update.message.text or "").strip().replace(",", "")
    try:
        amount = float(raw)
    except ValueError:
        await update.message.reply_text("That is not a number \u2014 type the amount again, e.g. 250")
        return PD_AMOUNT
    context.user_data["pd_amount"] = amount
    await update.message.reply_text("*[4/6] Currency?*", parse_mode=ParseMode.MARKDOWN, reply_markup=_pd_cur_kb())
    return PD_CUR


async def pd_cur_chosen(update, context):
    q = update.callback_query
    await q.answer()
    cur = q.data.split(":", 1)[1].upper()
    if cur not in dict(PAY_CURRENCIES):
        await _safe_edit_text(q, "Unknown currency."); _pd_reset(context)
        return ConversationHandler.END
    context.user_data["pd_cur"] = cur
    await _safe_edit_text(q, "*[5/6] How was it paid?*", parse_mode=ParseMode.MARKDOWN, reply_markup=_pd_type_kb())
    return PD_TYPE


async def pd_type_chosen(update, context):
    """[5/6] pay type -> store it, then show the confirm summary."""
    q = update.callback_query
    await q.answer()
    try:
        idx = int(q.data.split(":", 1)[1])
    except (IndexError, ValueError):
        idx = -1
    if idx < 0 or idx >= len(PD_TYPES):
        await _safe_edit_text(q, "Unknown pay type."); _pd_reset(context)
        return ConversationHandler.END
    context.user_data["pd_method"] = PD_TYPES[idx]
    await _safe_edit_text(q, _pd_summary(context), parse_mode=ParseMode.MARKDOWN, reply_markup=_pd_confirm_kb())
    return PD_CONFIRM


async def pd_confirm(update, context):
    q = update.callback_query
    await q.answer("Saving...")
    cid = context.user_data.get("pd_cid")
    amount = context.user_data.get("pd_amount")
    cur = context.user_data.get("pd_cur")
    if cid is None or amount is None or not cur:
        await _safe_edit_text(q, "Wizard state lost \u2014 send /paid again."); _pd_reset(context)
        return ConversationHandler.END
    name = context.user_data.get("pd_name", "?")
    pid, inv = _insert_payment(cid, name, amount, cur, context.user_data.get("pd_tiername"),
                               context.user_data.get("pd_method"), None, update)
    audit("paid", customer_id=cid, amount=amount, currency=cur, via="wizard", invoice_no=inv,
          operator=update.effective_user.username if update.effective_user else None)
    await _safe_edit_text(q, "Recorded %s (#%s): %s %s%s\nrecords only \u2014 nothing else changed" % (
        inv, pid, name, _money(amount, cur), (" \u00b7 " + context.user_data["pd_tierlabel"]) if context.user_data.get("pd_tierlabel") else ""),
        parse_mode=ParseMode.MARKDOWN)
    _pd_reset(context)
    return ConversationHandler.END


async def pd_back(update, context):
    q = update.callback_query
    await q.answer()
    custs = _pd_customers()
    await _safe_edit_text(q, _pd_pick_text(custs), parse_mode=ParseMode.MARKDOWN, reply_markup=_pd_pick_kb(custs))
    return PD_SELECT


async def pd_cancel(update, context):
    q = getattr(update, "callback_query", None)
    _pd_reset(context)
    if q:
        await q.answer(); await _safe_edit_text(q, "Payment wizard cancelled.")
    else:
        await update.message.reply_text("Payment wizard cancelled.")
    return ConversationHandler.END


def _pay_base():
    return ("FROM customer_payments WHERE kind='PAYMENT' "
            "AND id NOT IN (SELECT void_of FROM customer_payments WHERE void_of IS NOT NULL)")


def _pay_table(rows) -> str:
    """Fixed-width ledger inside a Markdown code fence.

    Telegram renders bot text in a proportional font, so columns only line up
    inside a code block. Values are truncated rather than escaped: a backslash
    shows literally inside a code span, and a stray backtick would break the
    fence -- so backticks are replaced.
    """
    def cell(v, width, right=False):
        s = str(v).replace("`", "'")
        if len(s) > width:
            s = s[:width - 1] + "\u2026"
        return s.rjust(width) if right else s.ljust(width)

    invs = [(r.get("invoice_no") or ("#%s" % r["id"])) for r in rows]
    names = [(r.get("customer_name") or "?") for r in rows]
    types = [(r.get("method") or "-") for r in rows]
    w_id = min(16, max(2, max(len(i) for i in invs)))
    w_nm = min(18, max(8, max(len(n) for n in names)))
    w_ty = min(11, max(4, max(len(t) for t in types)))
    out = [cell("ID", w_id) + "  " + cell("CUSTOMER", w_nm) + "  " + cell("DATE", 10)
           + "  " + cell("TYPE", w_ty) + "  " + cell("AMOUNT", 12, True)]
    out.append("-" * len(out[0]))
    for r, i, n, t in zip(rows, invs, names, types):
        out.append(cell(i, w_id) + "  " + cell(n, w_nm) + "  " + cell(str(r.get("paid_date") or ""), 10)
                   + "  " + cell(t, w_ty) + "  " + cell(_money(r.get("amount"), r.get("currency")), 12, True))
    return "```\n" + "\n".join(out) + "\n```"


async def cmd_payments(update, context):
    """/payments -> line-by-line ledger, newest first (ID/customer/date/amount);
       /payments all -> up to 200 rows; /payments <client> -> that client's history."""
    audit("payments")
    import app
    a = context.args or []
    if a and a[0].lower() not in ("all", "list"):
        cid, name = _resolve_customer(a[0])
        if cid is not None:
            rows = app.db_query("SELECT id, invoice_no, paid_date, amount, currency, method, reference, tier_name, kind, void_of FROM customer_payments WHERE customer_id = ? ORDER BY id DESC LIMIT 50", (cid,))
        else:
            rows = app.db_query("SELECT id, invoice_no, paid_date, amount, currency, method, reference, tier_name, kind, void_of FROM customer_payments WHERE customer_name = ? ORDER BY id DESC LIMIT 50", (name,))
        if not rows:
            await update.message.reply_text("No payments recorded for %s" % name); return
        voided = {r["void_of"] for r in rows if r["void_of"] is not None}
        tot = {}
        for r in rows:
            if r["kind"] == "PAYMENT" and r["id"] not in voided:
                tot[r["currency"] or "?"] = tot.get(r["currency"] or "?", 0) + float(r["amount"])
        head = ", ".join("%s" % _money(v, k) for k, v in tot.items()) or "0"
        lines = ["*%s* \u2014 paid %s" % (name, head)]
        for r in rows[:20]:
            tag = " (VOID)" if (r["kind"] == "VOID" or r["id"] in voided) else ""
            inv = r.get("invoice_no") or ("#%s" % r["id"])
            extra = " ".join(x for x in [r.get("tier_name"), r.get("method"), r.get("reference")] if x)
            lines.append(("%s %s %s %s%s" % (inv, r["paid_date"], _money(r["amount"], r["currency"]), extra, tag)).rstrip())
        await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)
        return
    limit = 200 if (a and a[0].lower() in ("all", "list")) else 30
    cnt = app.db_query("SELECT COUNT(*) n " + _pay_base())
    byc = app.db_query("SELECT currency, COUNT(*) n, COALESCE(SUM(amount),0) total " + _pay_base() + " GROUP BY currency ORDER BY currency")
    rows = app.db_query("SELECT id, invoice_no, customer_name, paid_date, amount, currency, method "
                        + _pay_base()
                        + " ORDER BY (invoice_no IS NULL), invoice_no DESC, id DESC LIMIT %d" % limit)
    vd = app.db_query("SELECT COUNT(*) n FROM customer_payments WHERE void_of IS NOT NULL")
    if not rows:
        await update.message.reply_text("No payments recorded yet."); return
    n_all = cnt[0]["n"] if cnt else 0
    totals = ", ".join("%s (%d)" % (_money(r["total"], r["currency"]), r["n"]) for r in byc) or "0"
    chunks = [rows[i:i + 40] for i in range(0, len(rows), 40)]
    msgs = []
    for idx, ch in enumerate(chunks):
        body = _pay_table(ch)
        if idx == 0:
            body = "*Payments received* \u2014 %d payment(s) \u00b7 %s\n\n%s" % (n_all, totals, body)
        if idx == len(chunks) - 1:
            tail = []
            if n_all > len(rows):
                tail.append("_showing newest %d of %d \u2014 /payments all (cap 200), or /payments <client>_" % (len(rows), n_all))
            if vd and vd[0]["n"]:
                tail.append("_%d voided payment(s) excluded_" % vd[0]["n"])
            if tail:
                body += "\n\n" + "\n".join(tail)
        msgs.append(body)
    for m in msgs:
        await update.message.reply_text(m, parse_mode=ParseMode.MARKDOWN)


async def cmd_dues(update, context):
    """/dues -> active clients past / within 7 days of expiry (read-only)."""
    audit("dues")
    import app
    rows = app.db_query("SELECT name, display_name, expires_at FROM customers "
                        "WHERE is_active = 1 AND expires_at IS NOT NULL AND expires_at < (NOW() + INTERVAL 7 DAY) "
                        "ORDER BY expires_at ASC LIMIT 60")
    if not rows:
        await update.message.reply_text("No active customers due within 7 days."); return
    lines = ["*Due / expiring (7d)*"]
    for r in rows:
        lines.append("%s \u2014 %s" % ((r.get("display_name") or r["name"]), r["expires_at"]))
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)


async def cmd_account(update, context):
    """/account <name> -> invoices + renewal count + payment totals for one client."""
    audit("account")
    import app
    a = context.args or []
    if not a:
        await update.message.reply_text("Usage: /account <client>"); return
    cid, name = _resolve_customer(a[0])
    if cid is not None:
        rows = app.db_query(
            "SELECT id, invoice_no, paid_date, amount, currency, method, reference, tier_name, kind, void_of "
            "FROM customer_payments WHERE customer_id = ? ORDER BY id ASC", (cid,))
        sub = "id `%s`" % cid
    else:
        rows = app.db_query(
            "SELECT id, invoice_no, paid_date, amount, currency, method, reference, tier_name, kind, void_of "
            "FROM customer_payments WHERE customer_name = ? ORDER BY id ASC", (name,))
        sub = "by name"
    if not rows:
        await update.message.reply_text("No payments recorded for %s" % name); return
    voided = {r["void_of"] for r in rows if r["void_of"] is not None}
    pays = [r for r in rows if r["kind"] == "PAYMENT" and r["id"] not in voided]
    tot = {}
    for r in pays:
        tot[r["currency"] or "?"] = tot.get(r["currency"] or "?", 0) + float(r["amount"])
    head = ", ".join(_money(v, k) for k, v in tot.items()) or "0"
    lines = ["*Account: %s* (%s)" % (name, sub),
             "Renewals: *%d*" % len(pays),
             "Total paid: %s" % head,
             "",
             "*Invoices / payments:*"]
    for r in rows:
        tag = " (VOID)" if (r["kind"] == "VOID" or r["id"] in voided) else ""
        inv = r.get("invoice_no") or ("#%s" % r["id"])
        extra = " ".join(x for x in [r.get("tier_name"), r.get("method"), r.get("reference")] if x)
        lines.append(("%s  %s  %s %s%s" % (inv, r["paid_date"], _money(r["amount"], r["currency"]), extra, tag)).rstrip())
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.MARKDOWN)


async def cmd_paidundo(update, context):
    """/paidundo <id> -> append a VOID row (nothing is ever deleted)."""
    audit("paidundo")
    import app
    a = context.args or []
    if not a or not a[0].isdigit():
        await update.message.reply_text("Usage: /paidundo <payment id>"); return
    pid = int(a[0])
    r = app.db_query("SELECT id, customer_name, amount, currency FROM customer_payments WHERE id = ?", (pid,))
    if not r:
        await update.message.reply_text("No payment #%d" % pid); return
    row = r[0]
    app.db_exec("INSERT INTO customer_payments (customer_id, customer_name, paid_date, amount, currency, kind, void_of, recorded_by, recorded_at) "
                "VALUES (NULL, ?, CURDATE(), 0, ?, 'VOID', ?, ?, NOW())",
                (row["customer_name"], row["currency"], pid, str(update.effective_user.id) if update.effective_user else ""))
    await update.message.reply_text("Voided #%d (%s %s) \u2014 appended a VOID row; nothing deleted." % (pid, row["customer_name"], _money(row["amount"], row["currency"])))


BOT_COMMANDS = [
    ("paid",      cmd_paid,      "Record a client payment (wizard)"),
    ("payments",  cmd_payments,  "Payments ledger (line by line) / a client history"),
    ("account",   cmd_account,   "Invoices + renewals + payments for a client"),
    ("dues",      cmd_dues,      "Active clients due within 7 days"),
    ("paidundo",  cmd_paidundo,  "Void a payment (appends a VOID row)"),
    ("start",      cmd_start,      "Restart / show welcome"),
    ("help",       cmd_help,       "Show all commands"),
    ("status",     cmd_status,     "Live gateway / SA / sessions summary"),
    ("stats",      cmd_stats,      "Long-term usage stats"),
    ("sessions",   cmd_sessions,   "List live + recent closed sessions"),
    ("customers",  cmd_customers,  "List all customers"),
    ("customer",   cmd_customer,   "Show one customer's devices and status"),
    ("creds",      cmd_creds,      "Show credentials for a customer/device"),
    ("disable",    cmd_disable,    "Disable a customer or device"),
    ("enable",     cmd_enable,     "Re-enable a customer or device"),
    ("freeze",     cmd_freeze,     "Freeze a client (tap to pick) - temp, auto-lifts"),
    ("unfreeze",   cmd_unfreeze,   "Unfreeze a client (tap to pick)"),
    ("disconnect", cmd_disconnect, "Force-disconnect a live session"),
    ("logs",       cmd_logs,       "Recent RADIUS auth events (last 30, 7d)"),
    ("bake",       cmd_bake,       "Generate a baked Windows .ps1 installer for a customer"),
    ("orphans",    cmd_orphans,    "List orphaned EAP identities (no portal device)"),
    ("deleteuser", cmd_deleteuser, "Delete a customer (with confirmation)"),
    ("renew",   cmd_renew,   "Renew a customer's tier (keeps same EAP identity)"),
    ("cleanup_orphans", cmd_cleanup_orphans, "Retire orphan users (no device) by user ID or 'all'"),
    ("renew_orphan",   cmd_renew_orphan,   "Restore an orphan user to a working customer (new password)"),
    ("health",     cmd_health,     "Infra health: services, container, disk, TLS cert"),
    ("usage",      cmd_usage,      "View-only data usage (no cap)"),
    ("audit",      cmd_audit,      "Tail portal audit log"),
    ("expiry",     cmd_expiry,     "Customers by expiry date (time-based cut-off)"),
]


async def _post_init_register_commands(application: Application) -> None:
    """Push BOT_COMMANDS to the BotFather /commands menu on bot startup.

    Idempotent -- Telegram replaces the existing list. Runs in both the
    gunicorn workers and bot-polling at startup; harmless because the API
    is rate-limited and we only do 1 call per start.
    """
    await application.bot.set_my_commands(
        [BotCommand(name, desc) for name, _handler, desc in BOT_COMMANDS]
    )


# ---------- Build Application ----------

def build_application() -> Application:
    from urllib.parse import urlparse

    # Recover any orphaned block markers from a previous bot crash
    # (see _startup_recover_orphaned_blocks docstring).
    _startup_recover_orphaned_blocks()
    ensure_payments_table()
    ensure_invoice_seq()
    from bot_persistence import MariaDBPersistence

    # Parse DB connection from /etc/vpn-portal.env DB_URL.
    # Format: mysql+pymysql://user:password@host:port/database
    db_url = os.environ.get("DB_URL", "mysql+pymysql://portal@127.0.0.1:3306/radius")
    parsed = urlparse(db_url)
    db_config = {
        "host": parsed.hostname or "127.0.0.1",
        "port": int(parsed.port) if parsed.port else 3306,
        "user": parsed.username or "portal",
        "password": parsed.password or "",
        "database": (parsed.path or "/radius").lstrip("/") or "radius",
    }
    persistence = MariaDBPersistence(db_config)

    application = Application.builder().token(TELEGRAM_TOKEN).persistence(persistence).post_init(_post_init_register_commands).build()

    whitelist = filters.User(user_id=ALLOWED_CHAT_ID)
    application.add_error_handler(_error_handler)
    application.add_handler(MessageHandler(~whitelist, reject_non_admin))

    # /create is now a ConversationHandler (interactive onboarding).
    # It must be registered BEFORE the command loop so it claims /create
    # before the regular CommandHandler does.
    # Use MultiWorkerConversationHandler (defined above in imports) instead
    # of the default ConversationHandler so cross-worker state persistence
    # works -- the default caches state per-instance, which fragments
    # across gunicorn --workers 4 workers.
    create_conv = MultiWorkerConversationHandler(
        entry_points=[
            CommandHandler("create", create_start, filters=whitelist),
        ],
        states={
            CLIENT_NAME: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, ct_client_name_entered),
                CommandHandler("cancel", ct_cancel),
            ],
            DURATION: [
                CallbackQueryHandler(ct_duration_chosen, pattern=r"^cd:"),
                CallbackQueryHandler(ct_duration_chosen, pattern=r"^cb$"),
                CallbackQueryHandler(ct_duration_chosen, pattern=r"^cx$"),
            ],
            CAP: [
                CallbackQueryHandler(ct_cap_chosen, pattern=r"^cc:"),
                CallbackQueryHandler(ct_cap_chosen, pattern=r"^cb$"),
                CallbackQueryHandler(ct_cap_chosen, pattern=r"^cx$"),
            ],
            SPEED: [
                CallbackQueryHandler(ct_speed_chosen, pattern=r"^cs:"),
                CallbackQueryHandler(ct_speed_chosen, pattern=r"^cb$"),
                CallbackQueryHandler(ct_speed_chosen, pattern=r"^cx$"),
            ],
            DEVICE_TYPE: [
                CallbackQueryHandler(ct_device_type_chosen, pattern=r"^cdt:"),
                CallbackQueryHandler(ct_device_type_chosen, pattern=r"^cb$"),
                CallbackQueryHandler(ct_device_type_chosen, pattern=r"^cx$"),
            ],
            NOTES: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, ct_notes_entered),
                CommandHandler("skip", ct_notes_entered),
                CommandHandler("back", ct_notes_entered),
                CommandHandler("cancel", ct_cancel),
            ],
            CONFIRM: [
                CallbackQueryHandler(ct_confirm, pattern=r"^cok$"),
                CallbackQueryHandler(ct_confirm, pattern=r"^cb$"),
                CallbackQueryHandler(ct_confirm, pattern=r"^cx$"),
            ],
        },
        fallbacks=[
            CommandHandler("cancel", ct_cancel),
        ],
        persistent=True,
        name="create_conv",
    )
    # Wire the shared persistence into the conversation handler so its overrides
    # can reload + write-through cross-worker (MultiWorkerConversationHandler uses
    # self.persistence_ref rather than relying on self.application which doesn't exist
    # in PTB 22 BaseHandler).
    create_conv.persistence_ref = persistence
    application.add_handler(create_conv)

    # /renew_orphan is a ConversationHandler too (tappable orphan wizard, 2026-11-01).
    # Same MultiWorker subclass; distinct callback prefixes (ro*) so the two
    # conversations can never claim each other's callbacks.
    renew_conv = MultiWorkerConversationHandler(
        entry_points=[
            CommandHandler("renew_orphan", cmd_renew_orphan, filters=whitelist),
        ],
        states={
            RO_SELECT: [
                CallbackQueryHandler(ro_orphan_selected, pattern=r"^ro:"),
                CallbackQueryHandler(ro_cancel, pattern=r"^rox$"),
            ],
            RO_DURATION: [
                CallbackQueryHandler(ro_duration_chosen, pattern=r"^rod:"),
                CallbackQueryHandler(ro_duration_chosen, pattern=r"^rob$"),
                CallbackQueryHandler(ro_cancel, pattern=r"^rox$"),
            ],
            RO_CAP: [
                CallbackQueryHandler(ro_cap_chosen, pattern=r"^roc:"),
                CallbackQueryHandler(ro_cap_chosen, pattern=r"^rob$"),
                CallbackQueryHandler(ro_cancel, pattern=r"^rox$"),
            ],
            RO_SPEED: [
                CallbackQueryHandler(ro_speed_chosen, pattern=r"^ros:"),
                CallbackQueryHandler(ro_speed_chosen, pattern=r"^rob$"),
                CallbackQueryHandler(ro_cancel, pattern=r"^rox$"),
            ],
            RO_CONFIRM: [
                CallbackQueryHandler(ro_confirm, pattern=r"^rok$"),
                CallbackQueryHandler(ro_confirm, pattern=r"^rob$"),
                CallbackQueryHandler(ro_cancel, pattern=r"^rox$"),
            ],
        },
        fallbacks=[CommandHandler("cancel", ro_cancel)],
        persistent=True,
        name="renew_orphan_conv",
    )
    renew_conv.persistence_ref = persistence
    application.add_handler(renew_conv)

    # /renew wizard (2026-11-12): bare /renew -> tappable client list -> duration
    # -> cap -> confirm. Registered after the other conversation handlers and before
    # the BOT_COMMANDS loop so it claims `renew` ahead of the plain CommandHandler.
    renew_wiz_conv = MultiWorkerConversationHandler(
        entry_points=[
            CommandHandler("renew", cmd_renew, filters=whitelist),
        ],
        states={
            RN_SELECT: [
                CallbackQueryHandler(rn_client_selected, pattern=r"^rn:"),
                CallbackQueryHandler(rn_cancel, pattern=r"^rnx$"),
            ],
            RN_DURATION: [
                CallbackQueryHandler(rn_duration_chosen, pattern=r"^rnd:"),
                CallbackQueryHandler(rn_back, pattern=r"^rnb$"),
                CallbackQueryHandler(rn_cancel, pattern=r"^rnx$"),
            ],
            RN_CAP: [
                CallbackQueryHandler(rn_cap_chosen, pattern=r"^rnc:"),
                CallbackQueryHandler(rn_back, pattern=r"^rnb$"),
                CallbackQueryHandler(rn_cancel, pattern=r"^rnx$"),
            ],
            RN_CONFIRM: [
                CallbackQueryHandler(rn_confirm, pattern=r"^rnk$"),
                CallbackQueryHandler(rn_back, pattern=r"^rnb$"),
                CallbackQueryHandler(rn_cancel, pattern=r"^rnx$"),
            ],
        },
        fallbacks=[CommandHandler("cancel", rn_cancel)],
        persistent=True,
        name="renew_wizard_conv",
    )
    renew_wiz_conv.persistence_ref = persistence
    application.add_handler(renew_wiz_conv)

    paid_conv = MultiWorkerConversationHandler(
        entry_points=[CommandHandler("paid", cmd_paid, filters=whitelist)],
        states={
            PD_SELECT: [CallbackQueryHandler(pd_client_selected, pattern=r"^pd:\d+$"),
                        CallbackQueryHandler(pd_cancel, pattern=r"^pdx$")],
            PD_TIER: [CallbackQueryHandler(pd_tier_chosen, pattern=r"^pdt:"),
                      CallbackQueryHandler(pd_back, pattern=r"^pdb$"),
                      CallbackQueryHandler(pd_cancel, pattern=r"^pdx$")],
            PD_AMOUNT: [MessageHandler(filters.TEXT & ~filters.COMMAND, pd_amount_entered),
                        CallbackQueryHandler(pd_cancel, pattern=r"^pdx$")],
            PD_CUR: [CallbackQueryHandler(pd_cur_chosen, pattern=r"^pdc:"),
                     CallbackQueryHandler(pd_back, pattern=r"^pdb$"),
                     CallbackQueryHandler(pd_cancel, pattern=r"^pdx$")],
            PD_TYPE: [CallbackQueryHandler(pd_type_chosen, pattern=r"^pdy:\d+$"),
                      CallbackQueryHandler(pd_cancel, pattern=r"^pdx$")],
            PD_CONFIRM: [CallbackQueryHandler(pd_confirm, pattern=r"^pdk$"),
                         CallbackQueryHandler(pd_cancel, pattern=r"^pdx$")],
        },
        fallbacks=[CommandHandler("cancel", pd_cancel)],
        persistent=True,
        name="paid_conv",
    )
    paid_conv.persistence_ref = persistence
    application.add_handler(paid_conv)

    # /freeze and /unfreeze wizards: tap a client instead of typing a name.
    # Registered before the BOT_COMMANDS loop so they claim the commands.
    freeze_conv = MultiWorkerConversationHandler(
        entry_points=[CommandHandler("freeze", cmd_freeze, filters=whitelist)],
        states={
            FZ_PICK: [CallbackQueryHandler(fz_person, pattern=r"^fz:\d+$"),
                      CallbackQueryHandler(fz_confirm, pattern=r"^fzx$")],
            FZ_DUR: [CallbackQueryHandler(fz_duration, pattern=r"^fzd:\d+$"),
                     CallbackQueryHandler(fz_duration, pattern=r"^fzb$"),
                     CallbackQueryHandler(fz_confirm, pattern=r"^fzx$")],
            FZ_CONFIRM: [CallbackQueryHandler(fz_confirm, pattern=r"^fzy$"),
                         CallbackQueryHandler(fz_duration, pattern=r"^fzb$"),
                         CallbackQueryHandler(fz_confirm, pattern=r"^fzx$")],
        },
        fallbacks=[CommandHandler("cancel", fz_cancel)],
        persistent=True,
        name="freeze_conv",
    )
    freeze_conv.persistence_ref = persistence
    application.add_handler(freeze_conv)

    unfreeze_conv = MultiWorkerConversationHandler(
        entry_points=[CommandHandler("unfreeze", cmd_unfreeze, filters=whitelist)],
        states={
            UFZ_PICK: [CallbackQueryHandler(ufz_person, pattern=r"^ufz:\d+$"),
                       CallbackQueryHandler(ufz_confirm, pattern=r"^ufzx$")],
            UFZ_CONFIRM: [CallbackQueryHandler(ufz_confirm, pattern=r"^ufzy$"),
                          CallbackQueryHandler(ufz_confirm, pattern=r"^ufzx$")],
        },
        fallbacks=[CommandHandler("cancel", ufz_cancel)],
        persistent=True,
        name="unfreeze_conv",
    )
    unfreeze_conv.persistence_ref = persistence
    application.add_handler(unfreeze_conv)

    for name, handler, _desc in BOT_COMMANDS:
        application.add_handler(CommandHandler(name, handler, filters=whitelist))

    # Inline keyboard callback for /sessions [Disconnect] buttons.
    # Pattern matches callback_data starting with "disc:" (eap_identity follows).
    application.add_handler(CallbackQueryHandler(cb_disconnect, pattern=r"^disc:"))

    return application