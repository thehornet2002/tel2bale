"""Delivery choices and ZIP-part uploads for oversized messages and files."""
import os
import secrets
import tempfile
import time

from pyrogram.types import CallbackQuery, Message

import config
from db import model_async
from services import archive_service, s3_service
from services.bale_service import bale_bot
from services.quota_service import check_and_update_quota, finalize_quota, rollback_quota
from utils.keyboards import build_back_keyboard, build_delivery_destination_keyboard
from utils.logger import get_logger

logger = get_logger(__name__)
_PENDING_FORWARDS: dict[str, dict] = {}
_MEBIBYTE = 1024 * 1024


def _clean_expired_forwards() -> None:
    cutoff = time.time() - 1800
    expired = [
        token for token, pending in _PENDING_FORWARDS.items()
        if pending.get("created_at", 0) < cutoff
    ]
    for token in expired:
        _PENDING_FORWARDS.pop(token, None)


def _s3_destinations_available(access_key: str | None, secret_key: str | None, endpoint: str | None) -> bool:
    return bool(access_key and secret_key and endpoint)


def _part_size_bytes() -> int:
    configured_size = config.MAX_FILE_SIZE or 20 * _MEBIBYTE
    return max(1024, min(configured_size, 45 * _MEBIBYTE) - 64 * 1024)


async def handle_large_message(
    message: Message,
    user_id: int,
    file_size: int,
    text_payload: str | None = None,
) -> bool:
    _clean_expired_forwards()
    access_key = await model_async.get_access_key(user_id)
    secret_key = await model_async.get_secret_key(user_id)
    endpoint = await model_async.get_s3_endpoint(user_id)
    has_s3 = _s3_destinations_available(access_key, secret_key, endpoint)
    can_split = model_async.is_split_upload_enabled()

    if not has_s3 and not can_split:
        await message.reply_text(
            "❌ حجم پیام یا فایل از حد ارسال مستقیم بیشتر است. لطفاً S3 را تنظیم کنید یا از مدیر بخواهید ارسال ZIP تکه‌ای را فعال کند.",
            reply_markup=build_back_keyboard(),
        )
        return True

    if has_s3 and can_split:
        token = secrets.token_urlsafe(18)
        _PENDING_FORWARDS[token] = {
            "user_id": user_id,
            "message": message,
            "file_size": file_size,
            "text_payload": text_payload,
            "created_at": time.time(),
        }
        await message.reply_text(
            "فایل در S3 آروان آپلود شود یا به‌صورت پارت‌های ZIP به بله ارسال گردد؟",
            reply_markup=build_delivery_destination_keyboard(
                token,
                [("☁️ آپلود روی S3 آروان", "s3"), ("📦 ارسال پارت‌های ZIP به بله", "parts")],
                callback_prefix="fw_dest",
            ),
        )
        return True

    destination = "s3" if has_s3 else "parts"
    await _deliver_large_message(message, user_id, file_size, destination, text_payload)
    return True


async def execute_pending_forward(
    callback: CallbackQuery,
    user_id: int,
    token: str,
    destination: str,
) -> None:
    _clean_expired_forwards()
    pending = _PENDING_FORWARDS.get(token)
    if not pending:
        await callback.answer("درخواست منقضی شده است.", show_alert=True)
        return
    if pending["user_id"] != user_id:
        await callback.answer("این درخواست متعلق به حساب شما نیست.", show_alert=True)
        return
    if not await model_async.get_bale_id(user_id) or not await model_async.get_bale_token(user_id):
        await callback.answer("شناسه بله یا توکن ربات بله تنظیم نشده است.", show_alert=True)
        return
    if destination not in {"s3", "parts"}:
        await callback.answer("مقصد انتخاب‌شده نامعتبر است.", show_alert=True)
        return
    if destination == "parts" and not model_async.is_split_upload_enabled():
        await callback.answer("ارسال ZIP تکه‌ای توسط مدیر غیرفعال شده است.", show_alert=True)
        return
    if destination == "s3":
        credentials = (
            await model_async.get_access_key(user_id),
            await model_async.get_secret_key(user_id),
            await model_async.get_s3_endpoint(user_id),
        )
        if not _s3_destinations_available(*credentials):
            await callback.answer("تنظیمات S3 آروان کامل نیست.", show_alert=True)
            return

    _PENDING_FORWARDS.pop(token, None)
    await callback.answer()
    await _deliver_large_message(
        pending["message"],
        user_id,
        pending["file_size"],
        destination,
        pending.get("text_payload"),
        status_message=callback.message,
    )


async def cancel_pending_forward(callback: CallbackQuery, user_id: int, token: str) -> None:
    _clean_expired_forwards()
    pending = _PENDING_FORWARDS.get(token)
    if not pending:
        await callback.answer("درخواست منقضی شده است.", show_alert=True)
        return
    if pending and pending["user_id"] != user_id:
        await callback.answer("این درخواست متعلق به حساب شما نیست.", show_alert=True)
        return
    _PENDING_FORWARDS.pop(token, None)
    await callback.answer("ارسال لغو شد.")
    try:
        await callback.message.edit_text("ارسال لغو شد.")
    except Exception:
        pass


async def _deliver_large_message(
    message: Message,
    user_id: int,
    file_size: int,
    destination: str,
    text_payload: str | None,
    status_message: Message | None = None,
) -> None:
    reservation_id = f"large_{secrets.token_urlsafe(18)}"
    if not await check_and_update_quota(user_id, file_size, reservation_id=reservation_id):
        await message.reply_text("حجم مجاز شما به اتمام رسیده است.")
        return

    local_path = None
    part_paths: list[str] = []
    status = status_message
    try:
        if not status:
            status = await message.reply_text("در حال آماده‌سازی فایل...")
        if text_payload is not None:
            descriptor, local_path = tempfile.mkstemp(prefix="bale-message-", suffix=".txt")
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                output.write(text_payload)
        else:
            local_path = await message.download(in_memory=False)
            if not local_path:
                raise RuntimeError("فایل دریافتی از تلگرام دانلود نشد.")

        caption = message.caption or ""
        if destination == "s3":
            access_key = await model_async.get_access_key(user_id)
            secret_key = await model_async.get_secret_key(user_id)
            endpoint = await model_async.get_s3_endpoint(user_id)
            if not _s3_destinations_available(access_key, secret_key, endpoint):
                raise RuntimeError("تنظیمات S3 آروان موجود نیست.")
            connection = await s3_service.create_connection(access_key, secret_key)
            link = await s3_service.upload_file(
                session=connection,
                file_path=local_path,
                endpoint_url=endpoint,
                user_id=user_id,
            )
            local_path = None
            result = f"لینک موقت (۱۵ دقیقه‌ای):\n{link}"
            if caption:
                result = f"{caption}\n\n{result}"
            await bale_bot.send_message(await model_async.get_bale_token(user_id), await model_async.get_bale_id(user_id), result)
            await status.edit_text(result)
        else:
            part_paths = archive_service.create_zip_parts(local_path, _part_size_bytes())
            bot_token = await model_async.get_bale_token(user_id)
            bale_id = await model_async.get_bale_id(user_id)
            if not bot_token or not bale_id:
                raise RuntimeError("شناسه بله یا توکن ربات بله تنظیم نشده است.")
            for index, part_path in enumerate(part_paths, start=1):
                part_caption = f"📦 پارت {index}/{len(part_paths)}"
                if index == 1 and caption:
                    part_caption = f"{caption[:700]}\n\n{part_caption}"
                await bale_bot.send_document(
                    bot_token,
                    bale_id,
                    part_path,
                    filename=f"part-{index:04d}.zip",
                    caption=part_caption,
                )
            await status.edit_text(f"✅ فایل در {len(part_paths)} پارت ZIP به بله ارسال شد.")

        await finalize_quota(reservation_id)
    except s3_service.S3StorageQuotaExceeded:
        await rollback_quota(user_id, file_size, reservation_id=reservation_id)
        from utils.keyboards import build_s3_purge_confirmation_keyboard
        await message.reply_text(
            "⚠️ فضای باکت S3 شما تکمیل شده است! آیا مایلید محتویات قدیمی باکت پاکسازی شود؟",
            reply_markup=build_s3_purge_confirmation_keyboard(),
        )
    except Exception as error:
        await rollback_quota(user_id, file_size, reservation_id=reservation_id)
        logger.error(f"[FORWARD] Large message delivery failed for user {user_id}: {error}")
        await message.reply_text(
            "❌ ارسال پیام یا فایل ناموفق بود. ممکن است بخشی از پارت‌ها پیش‌تر ارسال شده باشد.",
            reply_markup=build_back_keyboard(),
        )
    finally:
        archive_service.remove_files(part_paths)
        if local_path and os.path.exists(local_path):
            try:
                os.remove(local_path)
            except OSError as error:
                logger.warning(f"[FORWARD] Could not remove temporary file {local_path}: {error}")
