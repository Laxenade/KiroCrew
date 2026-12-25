"""What the chat says when a fast desktop run ends its turn, in the chat's reply language.

No agent writes these lines, so the languages the reply setting offers are held here. The
language is the one a prompt of the same turn would name: ``dashboard.preferred_language``,
else the one the chat was judged to be in (``kiro_crew.reply_language``), else the one the
decision model read the request in, else English.
"""

from __future__ import annotations

import asyncio
from typing import Any

#: By language: done; the line that answers it; a move left to the person; a password field;
#: a run that stopped part way and whose agent cannot be told.
_WORDS: dict[str, tuple[str, str, str, str, str]] = {
    "en": (
        "Done in {app}.",
        "It shows {result}.",
        "Needs you: I left {left} in {app} to you, because it may be hard to undo. "
        "Do that step yourself, then ask me for the rest.",
        "Needs you: {app} asks for a password. Do that step yourself, then ask me for the rest.",
        "I stopped part way in {app}. Look at what it shows, then ask me for the rest.",
    ),
    "zh-CN": (
        "已在 {app} 中完成。",
        "显示 {result}。",
        "需要你来：{app} 里的 {left} 可能很难撤销，我没有动。请你自己做这一步，再让我继续。",
        "需要你来：{app} 要求输入密码。请你自己做这一步，再让我继续。",
        "我在 {app} 中做到一半停下了。请先看看它显示什么，再让我继续。",
    ),
    "ja": (
        "{app} で完了しました。",
        "{result} と表示されています。",
        "対応が必要です：{app} の {left} は元に戻しにくい可能性があるため、操作していません。"
        "この手順はご自身で行い、続きをお申し付けください。",
        "対応が必要です：{app} がパスワードを求めています。"
        "この手順はご自身で行い、続きをお申し付けください。",
        "{app} での作業を途中で止めました。表示を確認してから、続きをお申し付けください。",
    ),
    "ko": (
        "{app}에서 완료했습니다.",
        "{result}(으)로 표시됩니다.",
        "직접 해 주세요: {app}의 {left}은(는) 되돌리기 어려울 수 있어 누르지 않았습니다. "
        "이 단계를 직접 한 다음 나머지를 요청하세요.",
        "직접 해 주세요: {app}에서 암호를 요구합니다. "
        "이 단계를 직접 한 다음 나머지를 요청하세요.",
        "{app}에서 중간에 멈췄습니다. 화면을 확인한 다음 나머지를 요청하세요.",
    ),
    "es": (
        "Listo en {app}.",
        "Muestra {result}.",
        "Te necesito: no toqué {left} en {app} porque puede ser difícil de deshacer. "
        "Haz ese paso y luego pídeme el resto.",
        "Te necesito: {app} pide una contraseña. Haz ese paso y luego pídeme el resto.",
        "Me detuve a medias en {app}. Mira lo que muestra y luego pídeme el resto.",
    ),
    "fr": (
        "C’est fait dans {app}.",
        "Résultat affiché : {result}.",
        "À toi : je n’ai pas touché à {left} dans {app}, car c’est peut-être difficile à annuler. "
        "Fais cette étape, puis demande-moi la suite.",
        "À toi : {app} demande un mot de passe. Fais cette étape, puis demande-moi la suite.",
        "Je me suis arrêté en cours de route dans {app}. Regarde ce qui s’affiche, "
        "puis demande-moi la suite.",
    ),
    "de": (
        "In {app} erledigt.",
        "Angezeigt wird {result}.",
        "Du bist dran: {left} in {app} habe ich nicht angefasst, weil es sich vielleicht schwer "
        "rückgängig machen lässt. Mach diesen Schritt selbst und bitte mich dann um den Rest.",
        "Du bist dran: {app} fragt nach einem Passwort. "
        "Mach diesen Schritt selbst und bitte mich dann um den Rest.",
        "Ich habe in {app} mittendrin aufgehört. "
        "Sieh dir die Anzeige an und bitte mich dann um den Rest.",
    ),
    "it": (
        "Fatto in {app}.",
        "Mostra {result}.",
        "Tocca a te: non ho toccato {left} in {app} perché potrebbe essere difficile da annullare. "
        "Fai tu questo passaggio, poi chiedimi il resto.",
        "Tocca a te: {app} chiede una password. Fai tu questo passaggio, poi chiedimi il resto.",
        "Mi sono fermato a metà in {app}. Guarda cosa mostra, poi chiedimi il resto.",
    ),
    "pt": (
        "Pronto em {app}.",
        "Mostra {result}.",
        "Preciso de você: não mexi em {left} em {app}, porque pode ser difícil de desfazer. "
        "Faça essa etapa e depois me peça o resto.",
        "Preciso de você: {app} pede uma senha. Faça essa etapa e depois me peça o resto.",
        "Parei no meio do caminho em {app}. Veja o que aparece e depois me peça o resto.",
    ),
    "ru": (
        "Готово в {app}.",
        "Показано: {result}.",
        "Нужно твоё участие: {left} в {app} я не трогаю, это может быть трудно отменить. "
        "Сделай этот шаг, а потом попроси меня продолжить.",
        "Нужно твоё участие: {app} просит пароль. "
        "Сделай этот шаг, а потом попроси меня продолжить.",
        "Работа в {app} остановлена на полпути. Посмотри, что там, а потом попроси меня продолжить.",
    ),
    "tr": (
        "{app} içinde tamamlandı.",
        "Gösterilen: {result}.",
        "Size ihtiyaç var: {app} içindeki {left} ögesine dokunmadım, geri alması zor olabilir. "
        "Bu adımı kendiniz yapın, sonra kalanını benden isteyin.",
        "Size ihtiyaç var: {app} parola istiyor. "
        "Bu adımı kendiniz yapın, sonra kalanını benden isteyin.",
        "{app} içinde yarıda durdum. Ne gösterdiğine bakın, sonra kalanını benden isteyin.",
    ),
    "hi": (
        "{app} में हो गया।",
        "यह दिख रहा है: {result}।",
        "तुम्हारी ज़रूरत है: {app} में {left} को मैंने नहीं छुआ, क्योंकि इसे वापस लेना मुश्किल हो सकता है। "
        "यह कदम खुद करो, फिर बाकी के लिए मुझसे कहो।",
        "तुम्हारी ज़रूरत है: {app} पासवर्ड माँग रहा है। यह कदम खुद करो, फिर बाकी के लिए मुझसे कहो।",
        "{app} में काम बीच में रुक गया। देखो कि क्या दिख रहा है, फिर बाकी के लिए मुझसे कहें।",
    ),
    "bn": (
        "{app}-এ হয়ে গেছে।",
        "দেখাচ্ছে: {result}।",
        "তোমাকে দরকার: {app}-এ {left} আমি ছুঁইনি, কারণ এটা ফেরানো কঠিন হতে পারে। "
        "এই ধাপটা নিজে করো, তারপর বাকিটা আমাকে বলো।",
        "তোমাকে দরকার: {app} পাসওয়ার্ড চাইছে। এই ধাপটা নিজে করো, তারপর বাকিটা আমাকে বলো।",
        "{app}-এ কাজ মাঝপথে থেমেছে। কী দেখাচ্ছে দেখো, তারপর বাকিটা আমাকে বলো।",
    ),
}
#: The languages a chat is judged to be in (``reply_language.NAMES``), as the setting names them.
_JUDGED = {"zh": "zh-CN", "ja": "ja", "ko": "ko"}


async def words(turn: Any, outcome: Any) -> str:
    """The line for *outcome* at the end of *turn*. ``""`` after a stop."""
    from kiro_crew.computer_use.desktop_agent import loop

    if outcome.kind == loop.STOPPED:
        return ""
    done, shows, left, password, part_way = _WORDS[await _language(turn, outcome.language)]
    if outcome.kind == loop.DONE:
        line = f"{done} {shows}" if outcome.result else done
    elif outcome.kind == loop.HANDOVER:
        line = part_way
    else:
        line = left if outcome.left else password
    return line.format(app=outcome.app, result=outcome.result, left=outcome.left)


async def _language(turn: Any, asked: str) -> str:
    from kiro_crew import reply_language
    from kiro_crew.config import live
    from kiro_crew.config.loader import KiroCrewConfig

    cfg: Any = live.snapshot() or await asyncio.to_thread(KiroCrewConfig.load)
    slot = turn.slot
    # Judged and kept on the chat as a turn of the agent does it.
    slot.reply_language, judged = reply_language.turn_language(
        slot.reply_language, turn.message, cfg
    )
    for code in (cfg.dashboard.preferred_language, _JUDGED.get(judged), asked):
        if code in _WORDS:
            return str(code)
    return "en"


__all__ = ["words"]
