"""
Module metadata for BotLinkStarter.
============================================================

DATA ONLY — this file must not import anything from the project.
It is read by the module's __init__.py (which copies the fields onto
the Module subclass) and by help_handler.py. Keeping it import-free
makes an import cycle structurally impossible.

Fields
------
name       Logical module name; must match the module's file/folder name.
category   One of: cleaning, forward, info, social, reaction, system, general.
desc       One-line Persian description shown next to the name in `help`.
help_text  Compact help shown in the `help` listing.
help_extra Detailed help shown via `help <module>`.
"""

name = "bot_link_starter"

category = "general"
desc = "استارت خودکار لینک‌های بات"

help_text = (
    "• `start` (Quote & Reply) | استارت خودکار لینک‌های باتِ بخش Quote‌شده\n"
)

help_extra = (
    "استارت خودکار لینک‌های بات\n"
    "\n"
    "لینک‌های باتِ بخش Quote‌شدهٔ یک پیام را به ترتیب پیدا می‌کند و برای\n"
    "هرکدام `/start` را به همان بات می‌فرستد.\n"
    "\n"
    "نحوهٔ کار:\n"
    "• در Saved Messages بخشی از پیام را Quote & Reply کنید و `start` بفرستید\n"
    "• فقط لینک‌های داخل بخش Quote‌شده استارت می‌شوند\n"
    "• اگر به کل پیام Reply کنید، کل آن بررسی می‌شود\n"
    "\n"
    "لینک‌های پشتیبانی‌شده:\n"
    "• `https://t.me/MyBot?start=ref123` (با یا بدون https)\n"
    "• لینک پشت متن (Create Link)\n"
    "• `tg://resolve?domain=MyBot&start=ref123`\n"
    "\n"
    "نکات مهم:\n"
    "• فقط به بات‌ها پیام فرستاده می‌شود، نه کاربر، گروه یا کانال\n"
    "• یک بات با چند `start` متفاوت، چند بار استارت می‌شود\n"
    "• بین دو استارت ۳ ثانیه فاصله است\n"
    "• «نیاز به بررسی» یعنی بات احتمالاً عضویت در کانال را خواسته است\n"
    "• در FloodWait کوتاه صبر می‌شود و در محدودیت طولانی اجرا متوقف می‌شود\n"
    "• `.extra disable bot_link_starter` اجرای در جریان را هم متوقف می‌کند\n"
)
