import asyncio
import json
from pathlib import Path

from redbot.core.errors import CogLoadError
from redbot.core.i18n import Translator
from redbot.core.utils import get_end_user_data_statement

_ = Translator("AutoPlay", __file__)
__red_end_user_data_statement__ = get_end_user_data_statement(__file__)


async def setup(bot):
    info_file = Path(__file__).with_name("info.json")
    try:
        info = json.loads(await asyncio.to_thread(info_file.read_text, encoding="utf-8"))
        required_intents = info["required_privileged_intents"]
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise CogLoadError(
            _("AutoPlay could not read required privileged intents from info.json.")
        ) from exc
    if not isinstance(required_intents, dict):
        raise CogLoadError(
            _("AutoPlay needs required_privileged_intents to be an object in info.json.")
        )

    intents = bot.intents
    missing_intents = [name for name in required_intents if not getattr(intents, name, False)]
    if missing_intents:
        raise CogLoadError(
            _(
                "AutoPlay requires these Discord intents to be enabled before it can load: {intents}"
            ).format(intents=", ".join(missing_intents))
        )

    from pylav.extension.red.utils.required_methods import pylav_auto_setup
    from .autoplay import AutoPlay

    await pylav_auto_setup(bot, AutoPlay)
