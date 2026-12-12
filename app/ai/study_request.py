import re

from app.ai.answer_policy import normalize


STUDY_ONLY = "Я помогаю с учёбой. Напишите тему, вопрос по предмету или само задание."
BOT_SUPPORT = ("По работе бота сообщите администратору, какая кнопка не сработала и что было на экране. "
               "По учебной теме можете написать вопрос сюда.")
MAX_ITEMS = 30

SMALL_TALK = re.compile(
    r"(?:(?:привет|здравствуй(?:те)?|добрый (?:день|вечер)|доброе утро|hello|hi)[ ,!.?]+)?"
    r"(?:привет(?:ик)?|здравствуй(?:те)?|добрый (?:день|вечер)|доброе утро|"
    r"как (?:у тебя |у вас )?(?:дела|жизнь)|(?:что|чем) (?:ты |вы )?(?:делаешь|занимаешься|делаете)|"
    r"как (?:ты|вы|поживаешь|поживаете)|спасибо(?: большое)?|пока|до свидания|давай поболтаем|"
    r"hi|hello|hey|how are you|how's it going|what are you doing|thanks|bye)"
)
SUPPORT = re.compile(
    r"\b(?:почему|зачем|когда|почин\w*|сломал\w*|не работ\w*|плохо работ\w*|завис\w*|ошибк\w*)\b"
    r".{0,55}\b(?:бот|телеграм-бот|параграф|кнопк\w*)\b|"
    r"\b(?:бот|телеграм-бот|параграф|кнопк\w*)\b.{0,55}"
    r"\b(?:не работ\w*|плохо работ\w*|не отвеч\w*|падает|сломал\w*|завис\w*|выдает ошибку)\b"
)
PERSONAL = re.compile(
    r"^(?:напиши|придумай|составь|дай|расскажи|поздравь|посоветуй|подбери)\b.{0,50}"
    r"\b(?:поздравлен\w*|анекдот\w*|туда сходить|что купить|прогноз погоды|гороскоп\w*|рецепт борща)\b"
)
SUBJECT = re.compile(
    r"\b(?:математик\w*|географ\w*|биологи\w*|анатом\w*|истори\w*|правов\w*|правоспособност\w*|"
    r"дееспособност\w*|юриспруден\w*|конституци\w*|судебн\w*|гражданск\w* право|уголовн\w* право|"
    r"экономик\w*|уравнени\w*|производн\w*|интеграл\w*|физик\w*|хими\w*|информатик\w*|"
    r"алгоритм\w*|программировани\w*|орфограф\w*|грамматик\w*|английск\w* язык\w*|"
    r"present simple|past simple|литератур\w*)\b|(?:\d|x)\s*[-+*/=]\s*(?:\d|x)"
)
REQUEST_COUNT = re.compile(
    r"(?:^|\b(?:дай(?:те)?|составь(?:те)?|подготовь(?:те)?|создай(?:те)?|приведи(?:те)?|"
    r"напиши(?:те)?|придумай(?:те)?|перечисли(?:те)?|реши(?:те)?|ответь(?:те)?|выдай(?:те)?|нужно|хочу|give|list|create)\b"
    r"(?:\s+\w+){0,4}?\s+)(\d{1,3})\s+(?:[а-яa-z]+\s+){0,2}?"
    r"(?:ответ\w*|карточ\w*|вопрос\w*|задач\w*|пример\w*|пункт\w*|аргумент\w*|упражнени\w*|"
    r"термин\w*|вариант\w*|определени\w*|тезис\w*|answers?|questions?|examples?|flashcards?|exercises?)\b"
)
NUMBERED_LINE = re.compile(r"(?m)^[ \t]*(?:\*\*)?(\d{1,3})[.)](?:\*\*)?[ \t]+\S")
ALL_QUESTIONS = re.compile(r"\b(?:ответь(?:те)? на все|реши(?:те)? все|разбери(?:те)? все)\b")


def local_study_decision(text):
    value = normalize(text).strip(" .!?")
    if SMALL_TALK.fullmatch(value) or PERSONAL.search(value):
        return "off_topic"
    if SUPPORT.search(value):
        return "support"
    if SUBJECT.search(value):
        return "allow"
    return None


def requested_count(text):
    value = normalize(text).lstrip()
    if match := REQUEST_COUNT.search(value):
        return int(match[1])
    if ALL_QUESTIONS.search(value):
        numbers = [int(number) for number in NUMBERED_LINE.findall(value)]
        if numbers and numbers == list(range(1, len(numbers) + 1)):
            return len(numbers)
    return None


def has_count(text, first, size):
    return [int(number) for number in NUMBERED_LINE.findall(text)] == list(range(first, first + size))
