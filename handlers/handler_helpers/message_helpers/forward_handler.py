"""
منطق اصلی فوروارد پیام‌ها از تلگرام به بله (شامل آپلود فایل‌های حجیم روی S3).
"""
import os
import secrets
from pyrogram.types import Message
from db import model_async
from services.bale_service import bale_bot
from services.quota_service import check_and_update_quota, rollback_quota, finalize_quota
from utils.keyboards import build_back_keyboard
from config import MAX_FILE_SIZE, IN_MEMORY
from utils.logger import get_logger

logger = get_logger(__name__)


def format_bale_error(error: Exception) -> str:
    """Format error string received from Bale API."""
    text = str(error).lower()

    if "unauthorized" in text:
        return "❌ توکن ربات بله نامعتبر است.\nلطفاً توکن را مجدداً بررسی کنید."
    if "chat not found" in text:
        return "❌ شناسه بله معتبر نیست یا ربات به آن دسترسی ندارد."
    if "forbidden" in text:
        return "❌ ربات بله اجازه ارسال پیام به این کاربر را ندارد."
    if "connection" in text:
        return "❌ ارتباط با سرورهای بله برقرار نشد.\nلطفاً کمی بعد دوباره تلاش کنید."

    logger.error(f"[BALE] Unhandled Bale forwarding error: {error}")
    return "❌ خطا در ارسال پیام به پیام‌رسان بله. لطفاً تنظیمات شناسه و توکن بله خود را بررسی نمایید."


async def forward(message: Message, user_id: int, bypass_captcha: bool = False):
    if message.text:
        text_val = message.text.strip()
        from services.downloader_service import is_media_url
        if is_media_url(text_val):
            from handlers.handler_helpers.message_helpers.media_handler import handle_media_link_request
            try:
                if await handle_media_link_request(message, user_id, text_val):
                    return
            except Exception as error:
                logger.error(f"[FORWARD] Media link processing failed for user {user_id}: {error}")
                await message.reply_text("❌ خطا در بررسی لینک دانلود. لطفاً دوباره تلاش کنید.")
                return

    bale_id = await model_async.get_bale_id(user_id)
    if not bale_id:
        await model_async.set_state(user_id, state='home')
        return await message.reply_text('خطا: شناسه بله شما یافت نشد.', reply_markup=build_back_keyboard())

    bot_token = await model_async.get_bale_token(user_id)
    if not bot_token:
        await model_async.set_state(user_id, state='home')
        return await message.reply_text(
            'لطفا توکن ربات را وارد کنید.',
            reply_markup=build_back_keyboard()
        )

    # 1. Handle Non-Media Messages First
    try:
        if message.text:
            if len(message.text) > 4096:
                from handlers.handler_helpers.message_helpers.large_file_handler import handle_large_message
                await handle_large_message(
                    message,
                    user_id,
                    len(message.text.encode("utf-8")),
                    text_payload=message.text,
                )
                return

            await bale_bot.send_message(bot_token, bale_id, message.text)
            return await message.reply_text('پیام با موفقیت ارسال شد.')

        if message.location:
            await bale_bot.send_location(bot_token, bale_id, message.location.latitude, message.location.longitude)
            return await message.reply_text('موقعیت مکانی با موفقیت ارسال شد.')

        if message.contact:
            await bale_bot.send_contact(bot_token, bale_id, message.contact.phone_number, message.contact.first_name, message.contact.last_name or "")
            return await message.reply_text('شماره تماس با موفقیت ارسال شد.')

    except Exception as e:
        return await message.reply_text(format_bale_error(e))

    # 2. Check Media Limitations
    if message.sticker:
        return await message.reply_text('این سرویس از سمت بله برای ربات‌ها بسته شده است.')

    media_obj = getattr(message, message.media.value) if message.media else None
    if not media_obj:
        return await message.reply_text('این نوع پیام پشتیبانی نمی‌شود.')

    # Verify captcha prior to file forwarding if enabled
    if not bypass_captcha and model_async.is_captcha_file_enabled() and not await model_async.check_admin(user_id):
        from handlers.handler_helpers.message_helpers.captcha_handler import issue_captcha, set_pending_file_message
        set_pending_file_message(user_id, message)
        await issue_captcha(message, user_id, "file_forward")
        return

    file_size = getattr(media_obj, 'file_size', 0)

    if file_size > MAX_FILE_SIZE:
        from handlers.handler_helpers.message_helpers.large_file_handler import handle_large_message
        await handle_large_message(message, user_id, file_size)
        return

    res_id = f"fwd_{secrets.token_urlsafe(24)}"
    has_quota = await check_and_update_quota(user_id, file_size, reservation_id=res_id)
    if not has_quota:
        return await message.reply_text('حجم مجاز شما به اتمام رسیده است.')

    # 3. Download and Forward Media
    file = None
    try:
        # Save status message reference for updates
        status_msg = await message.reply_text('درحال دانلود ...')
        file = await message.download(in_memory=IN_MEMORY)
        if file and IN_MEMORY:
            file.seek(0)

        await status_msg.edit_text('درحال ارسال به بله ...')
        caption = message.caption or ""

        if message.photo:
            await bale_bot.send_photo(bot_token, bale_id, file, caption)
        elif message.video:
            await bale_bot.send_video(bot_token, bale_id, file, caption)
        elif message.audio:
            await bale_bot.send_audio(bot_token, bale_id, file, caption)
        elif message.voice:
            await bale_bot.send_voice(bot_token, bale_id, file, caption)
        elif message.document:
            await bale_bot.send_document(bot_token, bale_id, file, message.document.file_name, caption)
        elif message.animation:
            await bale_bot.send_animation(bot_token, bale_id, file, caption)
        elif message.video_note:
            await bale_bot.send_video(bot_token, bale_id, file)
            await finalize_quota(res_id)
            await status_msg.edit_text('توجه: ویدئوی گرد به صورت ویدئوی معمولی ارسال شد.')
            return
        else:
            await rollback_quota(user_id, file_size, reservation_id=res_id)
            return await status_msg.edit_text('این نوع پیام پشتیبانی نمی‌شود.')

        await finalize_quota(res_id)
        await status_msg.edit_text('پیام با موفقیت ارسال شد.')

    except Exception as e:
        await rollback_quota(user_id, file_size, reservation_id=res_id)
        await message.reply_text(text=format_bale_error(e), reply_markup=build_back_keyboard())

    finally:
        if isinstance(file, str) and os.path.exists(file):
            try:
                os.remove(file)
                logger.info(f"Cleanup: Temporary file {file} deleted.")
            except Exception as cleanup_error:
                logger.error(f"Cleanup Error: Could not delete {file}. {cleanup_error}")