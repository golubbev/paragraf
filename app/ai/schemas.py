from datetime import date
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.ai.study_request import MAX_ITEMS


class Schema(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


Answer = Annotated[str, Field(min_length=1, max_length=4000)]


class HomeworkDraft(Schema):
    discipline_id: int | None
    text: Answer
    due_date: date | None
    type: Annotated[str, Field(min_length=1, max_length=40)]
    confidence: float = Field(ge=0, le=1)
    clarification: str | None


class Card(Schema):
    question: Answer
    answer: Answer


class Cards(Schema):
    cards: list[Card] = Field(min_length=1, max_length=MAX_ITEMS)


class Question(Schema):
    question: Answer
    options: list[Answer] = Field(min_length=2, max_length=5)
    correct: int
    explanation: Answer

    @model_validator(mode="after")
    def check_options(self):
        if not 0 <= self.correct < len(self.options) or len(set(self.options)) != len(self.options):
            raise ValueError("Некорректные варианты ответа")
        return self


class Quiz(Schema):
    questions: list[Question] = Field(min_length=1, max_length=MAX_ITEMS)


class SourceAnswer(Schema):
    text: Annotated[str, Field(min_length=1, max_length=48000)]
    sources: list[int] = Field(max_length=10)


class FileCard(Card):
    source: int = Field(ge=1)


class FileCards(Cards):
    cards: list[FileCard] = Field(min_length=1, max_length=MAX_ITEMS)


class FileQuestion(Question):
    source: int = Field(ge=1)


class FileQuiz(Quiz):
    questions: list[FileQuestion] = Field(min_length=1, max_length=MAX_ITEMS)


class OralGrade(Schema):
    correct: bool
    explanation: Answer


class StudyIntent(Schema):
    academic: bool
