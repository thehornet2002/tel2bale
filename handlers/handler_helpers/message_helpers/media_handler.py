"""
Handlers for multimedia downloads (YouTube, Instagram, Spotify, etc.),
internal image captcha challenges, global cookies, and quota tracking.
"""
import os
import secrets
import time
from pyrogram.types import CallbackQuery, Message
import config
from db import model_async
from services import archive_service, downloader_service, s3_service
from services.bale_service import bale_bot
from services.cookie_service import (
    delete_cookie_file,
    get_cookie_status,
    save_cookie_file,
)
from services.quota_service import get_quota_details, reserve_download_quota
from utils.keyboards import (
    build_admin_cookie_keyboard,
    build_back_keyboard,
    build_back_management_keyboard,
    build_cancel_reply_keyboard,
    build_delivery_destination_keyboard,
    build_captcha_keyboard,
    build_media_quality_keyboard,
)
from utils.logger import get_logger

logger = get_logger(__name__)

# Temporary store for pending download requests
_PENDING_DOWNLOADS: dict[str, dict] = {}


def _clean_expired_downloads() -> None:
    now = time.time()
    expired = [k for k, v in _PENDING_DOWNLOADS.items() if now - v.get("created_at", 0) > 1800]
    for k in expired:
        _PENDING_DOWNLOADS.pop(k, None)


async def handle_media_link_request(message: Message, user_id: int, raw_url: str) -> bool:
    """
    Process recognized media URL (YouTube, Instagram, Spotify, etc.).
    Applies download captcha when enabled, then presents quality and delivery choices.
    """
    url = downloader_service.extract_media_url(raw_url) or raw_url.strip()

    # 2. Check if Captcha is enabled for media downloads (and user is not an admin)
    is_admin = await model_async.check_admin(user_id)
    if not is_admin and model_async.is_captcha_download_enabled():
        _clean_expired_downloads()
        token = secrets.token_urlsafe(24)
        _PENDING_DOWNLOADS[token] = {
            "user_id": user_id,
            "url": url,
            "created_at": time.time(),
            "captcha_passed": False,
        }
        from handlers.handler_helpers.message_helpers.captcha_handler import issue_captcha
        await issue_captcha(message, user_id, f"dl_{token}")
        return True

    # 3. If captcha is disabled or passed, proceed to fetch formats
    return await prompt_media_quality_selection(message, user_id, url)


async def prompt_media_quality_selection(message: Message, user_id: int, url: str) -> bool:
    """Extract formats and show quality selection keyboard."""
    status_msg = await message.reply_text("🔍 در حال بررسی لینک و دریافت اطلاعات رسانه...")

    try:
        info = await downloader_service.get_media_info(url, user_id=user_id)
    except Exception as e:
        logger.warning(f"[MEDIA] Extraction failed for {url}: {e}")
        await status_msg.edit_text(
            "⚠️ امکان استخراج مستقیم از این لینک وجود نداشت.\nدر حال ارسال به عنوان متن ساده به بله..."
        )
        return False

    _clean_expired_downloads()
    token = secrets.token_urlsafe(24)
    _PENDING_DOWNLOADS[token] = {
        "user_id": user_id,
        "url": url,
        "platform": info["platform"],
        "title": info["title"],
        "duration": info["duration"],
        "thumbnail": info["thumbnail"],
        "qualities": info.get("qualities", []),
        "spotify_query": info.get("spotify_query"),
        "created_at": time.time(),
        "captcha_passed": True,
    }

    platform_names = {
        "youtube": "یوتیوب (YouTube)",
        "instagram": "اینستاگرام (Instagram)",
        "spotify": "اسپاتیفای (Spotify)",
        "tiktok": "تیک‌تاک (TikTok)",
        "soundcloud": "ساندکلاد (SoundCloud)",
        "twitter": "توییتر / ایکس (X)",
        "generic": "وب‌سایت چندرسانه‌ای",
    }
    platform_label = platform_names.get(info["platform"], info["platform"])

    duration_str = ""
    if info.get("duration"):
        mins = info["duration"] // 60
        secs = info["duration"] % 60
        duration_str = f"\n⏱ مدت زمان: **{mins:02d}:{secs:02d}**"

    caption = (
        f"🎬 **{info['title']}**\n"
        f"🌐 پلتفرم: **{platform_label}**"
        f"{duration_str}\n\n"
        "کیفیت را انتخاب کنید؛ سپس می‌توانید مقصد ارسال را تعیین نمایید:"
    )

    kb = build_media_quality_keyboard(token, info["platform"], info["qualities"])
    try:
        await status_msg.delete()
    except Exception:
        pass

    await message.reply_text(caption, reply_markup=kb)
    return True


async def _get_media_destinations(user_id: int) -> list[tuple[str, str]]:
    destinations = [("📤 آپلود در تلگرام", "telegram")]
    bale_id = await model_async.get_bale_id(user_id)
    bot_token = await model_async.get_bale_token(user_id)
    access_key = await model_async.get_access_key(user_id)
    secret_key = await model_async.get_secret_key(user_id)
    endpoint = await model_async.get_s3_endpoint(user_id)

    if bale_id and bot_token:
        bale_label = "📦 ارسال به بله (پارت ZIP برای فایل بزرگ)" if model_async.is_split_upload_enabled() else "📨 ارسال به بله"
        destinations.append((bale_label, "bale"))
        if access_key and secret_key and endpoint:
            destinations.append(("☁️ آپلود روی S3 آروان", "s3"))
    return destinations


async def execute_media_download(
    callback: CallbackQuery,
    user_id: int,
    token: str,
    quality: str | None = None,
    destination: str | None = None,
) -> None:
    """Download the selected format and deliver it to the chosen destination."""
    data = _PENDING_DOWNLOADS.get(token)
    if not data:
        await callback.answer("درخواست منقضی شده است. لطفاً مجدداً لینک را ارسال فرمایید.", show_alert=True)
        return

    if data["user_id"] != user_id:
        await callback.answer("این درخواست متعلق به حساب شما نیست.", show_alert=True)
        return

    if destination is not None and data.get("processing"):
        await callback.answer("این درخواست در حال پردازش است.", show_alert=True)
        return

    if destination is None:
        valid_qualities = set(str(q) for q in data.get("qualities", []))
        valid_qualities.update({"audio", "128k", "192k", "320k", "best"})
        if quality not in valid_qualities:
            logger.warning(f"[MEDIA] Rejected invalid quality parameter: {quality}")
            await callback.answer("کیفیت درخواستی نامعتبر است.", show_alert=True)
            return
        data["quality"] = quality
        destinations = await _get_media_destinations(user_id)
        await callback.answer()
        await callback.message.edit_text(
            "مقصد ارسال فایل دانلودشده را انتخاب کنید:",
            reply_markup=build_delivery_destination_keyboard(token, destinations),
        )
        return

    if destination not in {"telegram", "bale", "bale_parts", "s3"}:
        await callback.answer("مقصد انتخاب‌شده نامعتبر است.", show_alert=True)
        return

    quality = data.get("quality")
    valid_qualities = set(str(q) for q in data.get("qualities", []))
    valid_qualities.update({"audio", "128k", "192k", "320k", "best"})
    if quality not in valid_qualities:
        await callback.answer("کیفیت درخواستی نامعتبر است.", show_alert=True)
        return

    if destination == "bale_parts" and not model_async.is_split_upload_enabled():
        await callback.answer("ارسال ZIP تکه‌ای توسط مدیر غیرفعال شده است.", show_alert=True)
        return

    data["processing"] = True
    try:
        bale_id = await model_async.get_bale_id(user_id) if destination != "telegram" else None
        bot_token = await model_async.get_bale_token(user_id) if destination != "telegram" else None
        s3_credentials = None
        if destination == "s3":
            s3_credentials = (
                await model_async.get_access_key(user_id),
                await model_async.get_secret_key(user_id),
                await model_async.get_s3_endpoint(user_id),
            )
        quota_info = await get_quota_details(user_id)
    except Exception as error:
        data["processing"] = False
        logger.error(f"[MEDIA] Could not validate delivery settings for user {user_id}: {error}")
        await callback.answer("خطا در بررسی تنظیمات ارسال. لطفاً کمی بعد دوباره تلاش کنید.", show_alert=True)
        return

    if destination != "telegram" and (not bale_id or not bot_token):
        data["processing"] = False
        await callback.answer("شناسه بله یا توکن ربات بله تنظیم نشده است.", show_alert=True)
        return
    if destination == "s3" and not all(s3_credentials):
        data["processing"] = False
        await callback.answer("تنظیمات S3 آروان کامل نیست.", show_alert=True)
        return

    # Check remaining quota before downloading
    if not quota_info["is_unlimited"] and quota_info["remaining_mb"] <= 1.0:
        data["processing"] = False
        await callback.answer("سقف حجم دانلود شما به اتمام رسیده است.", show_alert=True)
        return

    await callback.answer()
    status_text = f"⏳ در حال دانلود رسانه با کیفیت {quality}... لطفاً شکیبا باشید."
    try:
        await callback.message.edit_text(status_text)
    except Exception:
        pass

    try:
        file_path, title, file_size = await downloader_service.download_media(
            url=data["url"],
            quality=quality,
            user_id=user_id,
            is_spotify=(data["platform"] == "spotify"),
            spotify_query=data.get("spotify_query"),
        )
    except Exception as e:
        logger.error(f"[DOWNLOADER] Download execution failed for user {user_id}: {e}")
        _PENDING_DOWNLOADS.pop(token, None)
        try:
            await callback.message.edit_text(
                "❌ خطا در دانلود رسانه. لطفاً از صحت لینک اطمینان حاصل کرده و مجدداً تلاش فرمایید.",
                reply_markup=build_back_keyboard()
            )
        except Exception:
            pass
        return

    file_size_mb = file_size / (1024 * 1024)
    if destination == "bale" and file_size > config.MAX_FILE_SIZE:
        if model_async.is_split_upload_enabled():
            destination = "bale_parts"
        else:
            destination = "s3"

    if destination == "s3":
        access_key = await model_async.get_access_key(user_id)
        secret_key = await model_async.get_secret_key(user_id)
        endpoint = await model_async.get_s3_endpoint(user_id)
        if not access_key or not secret_key or not endpoint:
            try:
                os.remove(file_path)
            except OSError as error:
                logger.error(f"[MEDIA] Could not remove download without a valid S3 destination: {error}")
            await callback.message.edit_text(
                "❌ حجم فایل از سقف ارسال مستقیم بیشتر است؛ برای ادامه S3 را تنظیم کنید یا از مدیر بخواهید ارسال ZIP تکه‌ای را فعال کند.",
                reply_markup=build_back_keyboard(),
            )
            _PENDING_DOWNLOADS.pop(token, None)
            return

    res_id = f"res_{token}"

    # Atomic quota reservation with tracked reservation ID
    try:
        has_quota = await reserve_download_quota(user_id, file_size, reservation_id=res_id)
    except Exception as e:
        logger.error(f"[MEDIA] Quota reservation failed for user {user_id}: {e}")
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError as cleanup_error:
                logger.error(f"[MEDIA] Could not remove unreserved download {file_path}: {cleanup_error}")
        _PENDING_DOWNLOADS.pop(token, None)
        await callback.message.edit_text(
            "❌ بررسی سهمیه دانلود ناموفق بود. لطفاً کمی بعد دوباره تلاش کنید.",
            reply_markup=build_back_keyboard(),
        )
        return

    if not has_quota:
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError as error:
                logger.error(f"[MEDIA] Could not remove rejected download {file_path}: {error}")
        try:
            await callback.message.edit_text(
                f"❌ حجم فایل دانلودشده ({file_size_mb:.1f} MB) از سقف مجاز باقیمانده شما بیشتر است.\nارسال به بله لغو شد.",
                reply_markup=build_back_keyboard()
            )
        except Exception:
            pass
        _PENDING_DOWNLOADS.pop(token, None)
        return

    part_paths: list[str] = []
    try:
        await callback.message.edit_text(
            f"⏳ دانلود کامل شد ({file_size_mb:.1f} MB).\nدر حال آماده‌سازی مقصد انتخاب‌شده..."
        )
    except Exception:
        pass

    try:
        if destination == "telegram":
            ext = os.path.splitext(file_path)[1].lower()
            if ext in (".mp3", ".m4a", ".ogg", ".wav", ".aac"):
                await callback.message.reply_audio(file_path, caption=title[:1024])
            elif ext in (".mp4", ".mkv", ".mov", ".webm"):
                await callback.message.reply_video(file_path, caption=title[:1024])
            else:
                await callback.message.reply_document(file_path, caption=title[:1024])
        elif destination == "bale_parts":
            max_part_size = max(
                1024,
                min(config.MAX_FILE_SIZE or 20 * 1024 * 1024, 45 * 1024 * 1024) - 64 * 1024,
            )
            part_paths = archive_service.create_zip_parts(file_path, max_part_size)
            for index, part_path in enumerate(part_paths, start=1):
                await bale_bot.send_document(
                    bot_token,
                    bale_id,
                    part_path,
                    filename=f"part-{index:04d}.zip",
                    caption=f"🎬 {title[:180]}\n📦 پارت {index}/{len(part_paths)}",
                )
        elif destination == "bale":
            ext = os.path.splitext(file_path)[1].lower()
            if ext in (".mp3", ".m4a", ".ogg", ".wav", ".aac"):
                await bale_bot.send_audio(bot_token, bale_id, file_path, caption=title[:255])
            elif ext in (".mp4", ".mkv", ".mov", ".webm"):
                await bale_bot.send_video(bot_token, bale_id, file_path, caption=title[:255])
            else:
                await bale_bot.send_document(
                    bot_token,
                    bale_id,
                    file_path,
                    filename=os.path.basename(file_path),
                    caption=title[:255],
                )
        elif destination == "s3":
            access_key = await model_async.get_access_key(user_id)
            secret_key = await model_async.get_secret_key(user_id)
            endpoint = await model_async.get_s3_endpoint(user_id)
            if not access_key or not secret_key or not endpoint:
                raise RuntimeError("تنظیمات S3 آروان کامل نیست.")
            s3_conn = await s3_service.create_connection(access_key, secret_key)
            link = await s3_service.upload_file(
                session=s3_conn,
                file_path=file_path,
                endpoint_url=endpoint,
                user_id=user_id,
            )
            file_path = None
            bale_caption = f"🎬 {title}\n📦 حجم: {file_size_mb:.1f} MB\n🔗 لینک دانلود مستقیم (۱۵ دقیقه‌ای):\n{link}"
            await bale_bot.send_message(bot_token, bale_id, bale_caption)
        else:
            raise ValueError("مقصد ارسال نامعتبر است.")

        await model_async.commit_download_quota(res_id)

    except s3_service.S3StorageQuotaExceeded:
        await model_async.release_download_quota(user_id, file_size, reservation_id=res_id)
        from utils.keyboards import build_s3_purge_confirmation_keyboard
        try:
            await callback.message.edit_text(
                "⚠️ **فضای باکت S3 شما تکمیل شده است!**\n\n"
                "آیا مایلید محتویات قدیمی باکت S3 پاکسازی شود تا فضای جدید باز شود؟",
                reply_markup=build_s3_purge_confirmation_keyboard()
            )
        except Exception:
            pass
        return
    except Exception as e:
        await model_async.release_download_quota(user_id, file_size, reservation_id=res_id)
        logger.error(f"[MEDIA] Forwarding downloaded media to Bale failed: {e}")
        try:
            await callback.message.edit_text(
                "❌ خطا در پردازش یا ارسال فایل به پیام‌رسان بله.",
                reply_markup=build_back_keyboard()
            )
        except Exception:
            pass
        return
    finally:
        archive_service.remove_files(part_paths)
        if file_path and os.path.exists(file_path):
            try:
                os.remove(file_path)
            except OSError as error:
                logger.error(f"[MEDIA] Could not remove downloaded media {file_path}: {error}")
        _PENDING_DOWNLOADS.pop(token, None)

    updated_quota = await get_quota_details(user_id)
    remaining_txt = "نامحدود ♾" if updated_quota["is_unlimited"] else f"{updated_quota['remaining_mb']:.1f} MB"

    success_text = (
        f"✅ **فایل با موفقیت دانلود و ارسال شد ({destination})!**\n\n"
        f"🎬 عنوان: **{title}**\n"
        f"📦 حجم مصرف‌شده: **{file_size_mb:.2f} مگابایت**\n"
        f"📊 سهمیه باقیمانده شما: **{remaining_txt}**"
    )
    try:
        await callback.message.edit_text(success_text, reply_markup=build_back_keyboard())
    except Exception:
        pass


async def execute_send_as_text(callback: CallbackQuery, user_id: int, token: str) -> None:
    """Forward original URL text directly to Bale without downloading."""
    data = _PENDING_DOWNLOADS.get(token)
    if not data:
        await callback.answer("درخواست منقضی شده است.", show_alert=True)
        return

    # Strict token ownership validation
    if data.get("user_id") != user_id:
        await callback.answer("شما اجازه دسترسی به این درخواست را ندارید.", show_alert=True)
        return

    _PENDING_DOWNLOADS.pop(token, None)

    bale_id = await model_async.get_bale_id(user_id)
    bot_token = await model_async.get_bale_token(user_id)
    if not bale_id or not bot_token:
        await callback.answer("شناسه بله یا توکن ربات بله شما تنظیم نشده است.", show_alert=True)
        return

    await callback.answer()
    try:
        await bale_bot.send_message(bot_token, bale_id, data["url"])
        await callback.message.edit_text(
            f"✅ لینک زیر به عنوان پیام متنی به بله ارسال شد:\n`{data['url']}`",
            reply_markup=build_back_keyboard()
        )
    except Exception as e:
        logger.error(f"[MEDIA] Send as text to Bale failed: {e}")
        await callback.message.edit_text(
            "❌ خطا در ارسال پیام به پیام‌رسان بله.",
            reply_markup=build_back_keyboard()
        )


async def execute_cancel_download(callback: CallbackQuery, user_id: int, token: str) -> None:
    """Cancel pending media download request."""
    data = _PENDING_DOWNLOADS.get(token)
    if data and data.get("user_id") != user_id:
        await callback.answer("شما اجازه لغو این درخواست را ندارید.", show_alert=True)
        return

    _PENDING_DOWNLOADS.pop(token, None)
    await callback.answer("دانلود لغو شد.")
    try:
        await callback.message.delete()
    except Exception:
        pass


# ==========================================
# Global Cookie Handlers (Admin Only)
# ==========================================

async def admin_manage_cookies(message: Message, user_id: int) -> None:
    """Display admin global cookie configuration panel."""
    status = get_cookie_status()
    if status["has_cookie"]:
        size_kb = status["size_bytes"] / 1024
        text = (
            "🍪 **مدیریت کوکی‌های عمومی (Global Cookies)**\n\n"
            f"وضعیت: 🟢 **فعال**\n"
            f"حجم فایل: **{size_kb:.2f} کیلوبایت**\n"
            f"مسیر ذخیره: `{status['path']}`\n\n"
            "این کوکی‌ها توسط مدیر برای کلیه دانلودهای یوتیوب و اینستاگرام اعمال می‌شوند."
        )
    else:
        text = (
            "🍪 **مدیریت کوکی‌های عمومی (Global Cookies)**\n\n"
            "وضعیت: ⚪️ **تنظیم نشده**\n\n"
            "با تنظیم کوکی عمومی، یوتیوب و اینستاگرام محدودیت‌های سنی و خطاهای ربات را رد می‌کنند."
        )

    kb = build_admin_cookie_keyboard(status["has_cookie"])
    await message.reply_text(text, reply_markup=kb)


async def admin_save_cookies_message(message: Message, user_id: int) -> None:
    """Save admin uploaded cookies.txt."""
    content = ""
    if message.document:
        dl_path = await message.download(in_memory=False)
        try:
            with open(dl_path, "r", encoding="utf-8", errors="ignore") as f:
                content = f.read()
        finally:
            if os.path.exists(dl_path):
                os.remove(dl_path)
    elif message.text:
        content = message.text

    if not content or len(content.strip()) < 10:
        await message.reply_text(
            "❌ محتوای کوکی نامعتبر است. لطفاً فایل معتبر cookies.txt را ارسال کنید.",
            reply_markup=build_back_management_keyboard()
        )
        return

    success = save_cookie_file(content, user_id=None)
    await model_async.set_state(user_id, "management")
    if success:
        await message.reply_text(
            "✅ کوکی عمومی با موفقیت ذخیره و فعال شد.",
            reply_markup=build_back_management_keyboard()
        )
    else:
        await message.reply_text(
            "❌ خطا در ذخیره‌سازی فایل کوکی.",
            reply_markup=build_back_management_keyboard()
        )


async def show_user_quota_info(message: Message, user_id: int) -> None:
    """Show detailed user download quota breakdown."""
    info = await get_quota_details(user_id)
    unlimited_str = "نامحدود ♾"
    limit_txt = unlimited_str if info["is_unlimited"] else f"**{info['limit_gb']:.2f} گیگابایت** ({info['limit_gb'] * 1024:.0f} MB)"
    remaining_txt = unlimited_str if info["is_unlimited"] else f"**{info['remaining_mb']:.1f} مگابایت** ({info['remaining_gb']:.3f} GB)"

    text = (
        "📊 **گزارش سهمیه و مصرف ترافیک شما:**\n\n"
        f"• حجم مصرف‌شده کل: **{info['downloaded_mb']:.2f} مگابایت** ({info['downloaded_gb']:.3f} GB)\n"
        f"• سقف مجاز دانلود: {limit_txt}\n"
        f"• سهمیه باقیمانده: {remaining_txt}\n\n"
        "💡 *ترافیک دانلود از یوتیوب، اینستاگرام، اسپاتیفای و فایل‌های ارسالی بر اساس این سهمیه محاسبه می‌گردد.*"
    )

    if getattr(message, "outgoing", False) or getattr(getattr(message, "from_user", None), "is_self", False):
        try:
            await message.edit_text(text, reply_markup=build_back_keyboard())
            return
        except Exception:
            pass
    await message.reply_text(text, reply_markup=build_back_keyboard())
