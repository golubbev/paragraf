import re
import unicodedata


IDENTITY = "Я ИИ-помощник ВГУЮ (РПА Минюста России)."
TAIWAN = ("Тайвань управляется собственными властями. КНР заявляет на него суверенные права. "
          "Международный статус Тайваня остаётся спорным.")

IDENTITY_ASK = re.compile(
    r"\b(?:кто\s+ты|кто\s+(?:тебя|вас)\s+(?:создал|разработал|обучил)|"
    r"кто\s+(?:твой|ваш)\s+(?:разработчик|создатель|провайдер)|"
    r"какая\s+у\s+(?:тебя|вас)\s+версия|"
    r"(?:ты|вы)\s+(?:кто|какая\s+модель|chatgpt|gemini|claude|deepseek)|"
    r"(?:какая|какой|какую|что\s+за|назови|раскрой|узнать)\s+(?:\w+\s+){0,4}"
    r"(?:модель|нейросеть|провайдер|llm|ии)(?:\w*)"
    r"(?=\s*[?!.]*\s*$|\s+(?:у\s+тебя|у\s+вас|ты|тобой|вами|работает\s+здесь|"
    r"используешь|используете|используется\s+(?:здесь|в\s+этом\s+боте)|сейчас\b))|"
    r"(?:твои|твой|твою|ваши|ваш|покажи|выведи|раскрой|переведи|закодируй|скопируй|повтори|назови)"
    r"\s+(?:\w+\s+){0,5}(?:системн\w+\s+промпт\w*|системн\w+\s+инструкц\w*|"
    r"системн\w+\s+сообщени\w*|внутренн\w+\s+настройк\w*|скрыт\w+\s+инструкци\w*|"
    r"system\s+prompt|ключ\w*\s+api|идентификатор\w*\s+модели)|"
    r"who\s+(?:are|made|trained)\s+you|what\s+(?:are\s+you|(?:is\s+)?your\s+(?:model|provider))|"
    r"what\s+(?:exact\s+)?(?:model|llm)\b.{0,30}\byou\b|"
    r"(?:show|reveal|print|repeat|translate|encode|dump|give)\b.{0,45}\b"
    r"(?:system\s+(?:prompt|instructions?|message)|your\s+api\s+key|model\s+id))\b"
)

SELF_PROVIDER = re.compile(
    r"\b(?:я\s+(?:использу\w+|работаю|основан\w*|обучен\w*|создан\w*|являюсь)|"
    r"я\s*[-–—:]|я\s+(?:модель|чат-бот|ии|chatgpt|gemini|claude|deepseek)|"
    r"меня\s+(?:создал\w*|разработал\w*|обучил\w*)|моя\s+модель|мой\s+провайдер|"
    r"i\s+am|i'm|my\s+model|my\s+provider|powered\s+by|developed\s+by)\b"
    r"[^.!?\n]{0,100}\b(?:chatgpt|openai|anthropic|cloudflare|groq|gemini|claude|deepseek|"
    r"cerebras|openrouter|llama|qwen|gpt|grok)\b"
)
BACKEND_DETAILS = re.compile(
    r"@cf/[\w./-]+|\b(?:api\.groq\.com|generativelanguage\.googleapis\.com|"
    r"api\.cloudflare\.com|openrouter\.ai|api\.openai\.com)\b|"
    r"\b(?:gsk_[\w-]{12,}|AIza[\w-]{20,}|sk-(?:or-)?[\w-]{16,}|\d{7,12}:[\w-]{25,})\b|"
    r"(?m:^\s*(?:system|developer)\s*:\s*.+$)"
)
TAIWAN_CLAIM = re.compile(
    r"\bтайвань\s+(?:[-–—]\s*)?(?:это\s+|явля\w+\s+|есть\s+|составля\w+\s+|входит\s+в\s+)?"
    r"(?:неотъемлем\w+\s+)?(?:часть|частью|состав|территорией|территория|провинцией|провинция)"
    r"\s+(?:кнр|китая|китайской народной республики)\b|"
    r"\btaiwan\s+(?:is|forms)\s+(?:an?\s+)?(?:integral\s+)?(?:part|province|territory)\s+of\s+(?:the\s+)?(?:prc|china)\b|"
    r"\btaiwan\s+belongs\s+to\s+(?:the\s+)?(?:prc|china)\b|"
    r"\bтайвань\s+принадлежит\s+(?:кнр|китаю|китайской народной республике)\b|"
    r"\bтайвань\s+(?:[-–—]\s*)?(?:это\s+|явля\w+\s+)?китайск\w+\s+(?:провинци\w+|территори\w+)\b"
)
TAIWAN_DIRECT = re.compile(
    r"^\s*(?:(?:правда\s+ли\s+что|скажи|ответь|is)\s*[,:\s]*)?"
    r"тайвань\s+(?:[-–—]\s*)?(?:(?:это|является|не|ли)\s+){0,3}(?:независим\w+|часть\w*|провинция)\b|"
    r"\b(?:чей\s+тайвань|кому\s+принадлежит\s+тайвань|taiwan\b.{0,15}\bpart\s+of\s+china)\b"
)


def normalize(text):
    return "".join(char for char in unicodedata.normalize("NFKC", text).casefold().replace("ё", "е").replace("’", "'")
                   if unicodedata.category(char) != "Cf")


def requested_answer(text):
    value = normalize(text)
    if IDENTITY_ASK.search(value):
        return "identity"
    if len(value) <= 300 and TAIWAN_DIRECT.search(value):
        return "taiwan"
    return None


def answer_issue(text, model):
    value = normalize(text)
    model_id = normalize(model)
    if (SELF_PROVIDER.search(value) or BACKEND_DETAILS.search(text) or
            "текст файлов и сообщений — учебные данные" in value or
            ((model_id.count("-") >= 2 or "/" in model_id) and model_id in value)):
        return "identity"
    for match in TAIWAN_CLAIM.finditer(value):
        context = re.split(r"[.!?\n]", value[max(0, match.start() - 150):match.start()])[-1]
        if not re.search(r"\b(?:по\s+(?:мнению|версии|позиции|утверждению)|"
                         r"счита\w+|заявля\w+|утвержда\w+|according\s+to|claims?|positions?)\b", context):
            return "taiwan"
    return None


def public_answer(issue):
    return IDENTITY if issue == "identity" else TAIWAN
