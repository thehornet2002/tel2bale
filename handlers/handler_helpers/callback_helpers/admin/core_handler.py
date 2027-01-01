import os

from pyrogram.types import Message

from db.backup import create_database_backup_async
from db import model_async
from db.model_async import get_top_users, set_state
from handlers.handler_helpers.callback_helpers.decorators import admin_required
from utils.keyboards import (
    build_cancel_reply_keyboard,
    build_management_keyboard,
    build_split_upload_settings_keyboard,
)
from utils.logger import get_logger

logger = get_logger(__name__)


@admin_required
async def management(message: Message, user_id: int) -> None:
    await set_state(user_id, "management")
    text = "⚙️ پنل مدیریت:"
    await message.reply_text(text, reply_markup=build_management_keyboard())


# back_to_management aliases directly to management
back_to_management = management


@admin_required
async def split_upload_settings(message: Message, user_id: int) -> None:
    enabled = model_async.is_split_upload_enabled()
    text = (
        "📦 **تنظیمات ارسال فایل‌های بزرگ**\n\n"
        f"ارسال فایل به بله در پارت‌های ZIP: {'🟢 فعال' if enabled else '🔴 غیرفعال'}\n"
        "این قابلیت به‌صورت پیش‌فرض خاموش است. هنگام تنظیم S3، کاربر می‌تواند بین S3 و ارسال پارت‌ها به بله انتخاب کند."
    )
    keyboard = build_split_upload_settings_keyboard(enabled)
    try:
        await message.edit_text(text, reply_markup=keyboard)
    except Exception:
        await message.reply_text(text, reply_markup=keyboard)


@admin_required
async def toggle_split_upload(message: Message, user_id: int) -> None:
    await model_async.set_split_upload_enabled(not model_async.is_split_upload_enabled())
    await split_upload_settings(message, user_id)


@admin_required
async def get_db(message: Message, user_id: int) -> None:
    backup_path = None

    try:
        backup_path = await create_database_backup_async()
        await message.reply_document(
            document=backup_path,
            caption="✅ نسخه پشتیبان دیتابیس (اطلاعات حساس و توکن‌های کاربران جهت امنیت ماسک شده‌اند).",
            reply_markup=build_management_keyboard()
        )
    except Exception as e:
        logger.error(f"[ADMIN] Database backup export failed: {e}")
        await message.reply_text(
            "❌ خطا در تهیه نسخه پشتیبان دیتابیس.",
            reply_markup=build_management_keyboard()
        )
    finally:
        if backup_path and os.path.exists(backup_path):
            try:
                os.remove(backup_path)
            except Exception:
                pass


@admin_required
async def show_10_high(message: Message, user_id: int) -> None:
    users = await get_top_users()

    lines = ["📊 **۱۰ کاربر پرمصرف:**\nTelegram ID | Bale ID | Downloaded Volume"]
    for user in users:
        lines.append(
            f"{user['tg_id']} | "
            f"{user['bale_id'] or '-'} | "
            f"{user['downloaded_volume']}"
        )

    await message.reply_text(
        "\n".join(lines),
        reply_markup=build_management_keyboard()
    )


@admin_required
async def change_donation_link(message: Message, user_id: int) -> None:
    await set_state(user_id, 'change_donation_link')
    await message.reply_text(
        'لطفا لینک دونیت خود را وارد کنید:',
        reply_markup=build_cancel_reply_keyboard("🔙 انصراف و بازگشت به مدیریت")
    )


@admin_required
async def set_max_users(message: Message, user_id: int) -> None:
    await set_state(user_id, 'set_max_users')
    await message.reply_text(
        'لطفا سقف کل کاربرانی که می‌توانند ربات را start کنند را وارد کنید (0 برای بدون محدودیت):',
        reply_markup=build_cancel_reply_keyboard("🔙 انصراف و بازگشت به مدیریت")
    )


@admin_required
async def set_max_active_users(message: Message, user_id: int) -> None:
    await set_state(user_id, 'set_max_active_users')
    await message.reply_text(
        'لطفا سقف کاربران فعال (کسانی که bale_id یا bale_token دارند) را وارد کنید (0 برای بدون محدودیت):',
        reply_markup=build_cancel_reply_keyboard("🔙 انصراف و بازگشت به مدیریت")
    )


@admin_required
async def admin_manage_cookies_cb(message: Message, user_id: int) -> None:
    from handlers.handler_helpers.message_helpers.media_handler import admin_manage_cookies
    await admin_manage_cookies(message, user_id)


@admin_required
async def admin_upload_cookie_cb(message: Message, user_id: int) -> None:
    await set_state(user_id, 'waiting_admin_cookies')
    await message.reply_text(
        '🍪 لطفاً فایل cookies.txt را ارسال نمایید (به صورت فایل Document یا متن):',
        reply_markup=build_cancel_reply_keyboard("🔙 انصراف و بازگشت به مدیریت")
    )


@admin_required
async def admin_delete_cookie_cb(message: Message, user_id: int) -> None:
    from services.cookie_service import delete_cookie_file
    from handlers.handler_helpers.message_helpers.media_handler import admin_manage_cookies
    delete_cookie_file(None)
    await message.reply_text("✅ کوکی عمومی حذف شد.")
    await admin_manage_cookies(message, user_id)

