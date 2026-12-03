from dataclasses import dataclass, replace
import logging
import re
import unicodedata
from uuid import UUID

import httpx
from pydantic import BaseModel, Field

from app.conversation_state import ConversationState, PastAnswer, recent_answers
from app.schemas import Document
from app.services.ollama_service import OllamaService

logger = logging.getLogger(__name__)

# 생략 표현에만 이전 주제를 붙입니다. 독립 질문은 원문 전체 검색이 기본입니다.
CONNECTIVE = re.compile(r"^(?:(?:그러면|그렇다면|그럼|그리고|그런데|그러니까)[,\s]*)+")
DEICTIC = re.compile(r"^(?:그것|그거|거기|그곳|이 경우|그 경우|해당 (?:문서|사업|규정)|그 (?:문서|사업|규정|사람))")
ATTRIBUTE = re.compile(
    r"^(?:(?:신청|지원|제출|접수|지급|결제|카드|할부|선발|연임|재임)\s*)?"
    r"(?:기간|기한|임기|자격|조건|대상|방법|절차|서류|금액|비용|기준|횟수|예외|할부|카드|연임|신청|결제)"
    r"(?:은|는|이|가|을|를|도|로|으로)?(?:\s*(?:어떻|어떻게|뭔|뭐|무엇|가능|되|됩|알려|언제|얼마|몇|있|인가|이에|예요).*)?$"
)
SWITCH = re.compile(r"^(.+?(?:사업|제도|센터|규정|회칙|사업단|학과|부서|프로그램|장학금))(?:은|는)(?:요)?$")
DOCUMENT = re.compile(r"\.pdf|문서|규정|회칙|설명서|안내서|지침|파일", re.I)
LIMIT = re.compile(r"(?:에서만|(?:으)?로만|안에서만|내에서만|에\s*한[하해]|만(?:을)?\s*(?:참고|근거|검색|사용)|(?:을|를)?\s*(?:기준|근거)(?:으로|로))")
COMPARE = re.compile(r"비교|차이|공통점|다른\s*점|vs\.?(?:\s|$)", re.I)
GLOBAL = re.compile(r"(?:전체|모든|전부|모두|전\s*문서)")
EXTREMUM = re.compile(r"가장|제일|최대|최소|최고|최저")
GREETING = re.compile(r"(?:안녕(?:하세요|하십니까)?|반가워요?|고마워(?:요)?|감사(?:합니다|해요)|수고했어|hello|thanks)", re.I)
REFINEMENT = re.compile(
    r"(?:(?:방금|위|이전|직전|앞의)\s*)?(?:(?:답변|내용|설명)(?:을|를)?\s*)?"
    r"(?:(?:표|목록|한\s*줄|세\s*줄|한\s*문장)(?:로|으로)\s*|다시\s*|짧게\s*|간단히\s*)?"
    r"(?:요약|정리|줄여|바꿔)(?:해|해서)?\s*(?:줘|주세요|줄래|주실래요)?"
)
PARTICLES = re.compile(r"(?:에서는|에게는|에서도|에서|으로|에게|만의|에는|까지|부터|처럼|보다|의|은|는|을|를|이|가|와|과|도|만|에)$")
WORD = re.compile(r"[^\W_]+", re.UNICODE)
ENDING = re.compile(r"\s*(?:어떻게\s*(?:되나요|되나|돼요)|(?:무엇|누구|어떤 것)인가요|뭔가요|알려\s*(?:줘|주세요)|설명해\s*(?:줘|주세요))$")
NOISE = {"어떻게", "어떤", "무엇", "무엇인가요", "알려", "주세요", "문서", "기준으로", "규정", "사업", "설명서"}


def words(text: str) -> list[str]:
    """검색어와 근거를 대조할 때 조사와 표기 차이를 줄입니다."""
    tokens = WORD.findall(unicodedata.normalize("NFKC", text).casefold())
    return [PARTICLES.sub("", token) if len(token) > 2 else token for token in tokens]


def clean(text: str) -> str:
    return CONNECTIVE.sub("", text.strip()).strip(" \t\n?!.,~。？！」")


def topic_of(question: str) -> str:
    topic = ENDING.sub("", clean(question)).strip()
    topic = PARTICLES.sub("", topic).strip()
    owner, separator, attribute = topic.rpartition("의 ")
    if separator and ATTRIBUTE.fullmatch(attribute):
        return owner.strip()
    facet = asked_attribute(topic)
    if facet and topic.endswith(facet) and topic != facet:
        topic = topic.removesuffix(facet).strip()
    return topic or clean(question)


def _name(text: str) -> str:
    return " ".join(WORD.findall(unicodedata.normalize("NFKC", text).casefold()))


def document_mentions(text: str, documents: list[Document]) -> list[list[Document]]:
    """사용자가 쓴 이름을 카탈로그에서 찾고 같은 위치의 동명 후보를 보존합니다."""
    text = _name(text)
    hits = []
    for doc in documents:
        tokens = _name(doc.filename.rsplit(".", 1)[0]).split()
        # 가장 긴 정확한 이름이 같은 위치의 약칭보다 우선합니다.
        for length in range(len(tokens), 0, -1):
            alias = " ".join(tokens[:length])
            if length < len(tokens) and (len(alias) < 2 or alias in NOISE):
                continue
            pattern = r"(?<!\w)" + r"\s*".join(map(re.escape, tokens[:length]))
            pattern += r"(?=\s|$|(?:은|는|과|와|의|을|를|이랑|랑|하고|에서만|에서|만|도)(?:\s|$))"
            for match in re.finditer(pattern, text):
                hits.append((match.start(), match.end(), doc))
    groups: list[list[Document]] = []
    start = end = -1
    for left, right, doc in sorted(hits, key=lambda hit: (hit[0], -hit[1])):
        if left >= end:
            groups.append([doc])
            start, end = left, right
        elif left == start and right == end and doc not in groups[-1]:
            groups[-1].append(doc)
    return groups


@dataclass(frozen=True)
class Turn:
    # 검색 정책은 서버에서만 결정합니다. preferred_ids는 확대 가능하고 restricted_ids는 강제 범위입니다.
    question: str
    query: str
    topic: str
    mode: str = "search"
    preferred_ids: tuple[UUID, ...] = ()
    restricted_ids: tuple[UUID, ...] = ()
    rewrite: bool = False
    follow_up: bool = False
    focus: str = ""
    anchor: str = ""
    notice: str = ""
    pending: str = ""
    exhaustive: bool = False
    compare_subjects: tuple[str, ...] = ()

    def state(self, status: str, cited: tuple[UUID, ...] = ()) -> ConversationState:
        return ConversationState(
            self.topic, self.restricted_ids, self.query, cited,
            (self.pending or self.question) if status != "answered" else "", status,
        )


def _ask(turn: Turn, documents: list[Document], candidates: list[Document] | None = None) -> Turn:
    choices = [doc.filename for doc in (candidates or documents)[:5]]
    message = "어느 문서를 기준으로 볼까요?" if turn.mode != "compare" else "비교할 문서를 각각 알려 주세요."
    if choices:
        message += " 선택 가능한 문서: " + ", ".join(choices)
    elif not documents:
        message = "현재 검색할 수 있는 문서가 없습니다."
    return replace(turn, mode="clarify", notice=message, rewrite=False)


def asked_attribute(text: str) -> str:
    # 문서 지정 구문을 벗어난 실제 질문의 속성을 뽑아 근거 부족을 판별합니다.
    attributes = re.findall(r"임기|신청\s*(?:기간|자격|조건|방법|기한)|결제\s*방법|연임|할부", text)
    return " ".join(attributes)


def _prior_ids(state: ConversationState, history: list[PastAnswer]) -> tuple[UUID, ...]:
    if state.status != "answered":
        return ()
    ids = list(state.last_referenced_document_ids)
    for answer in reversed(history):
        if len(ids) >= 2:
            break
        ids.extend(doc_id for doc_id in answer.document_ids if doc_id not in ids)
    return tuple(ids)


def _document_turn(
    turn: Turn, groups: list[list[Document]], documents: list[Document], state: ConversationState,
    history: list[PastAnswer], comparing: bool, reply: bool,
) -> Turn:
    by_id = {doc.id: doc for doc in documents}
    turn = replace(turn, mode="compare" if comparing else "search")
    ambiguous = [doc for group in groups if len(group) > 1 for doc in group]
    if ambiguous:
        return _ask(turn, documents, ambiguous)
    ids = tuple(dict.fromkeys(group[0].id for group in groups))
    if comparing and reply:
        ids = tuple(dict.fromkeys((*state.active_document_ids, *ids)))
    if not ids and re.search(r"(?:두|이|그|위|이전|해당|같은|방금)\s*(?:개|가지|규정|문서|사업|파일)", turn.question):
        ids = _prior_ids(state, history) if comparing else state.active_document_ids or state.last_referenced_document_ids
        if len(ids) != (2 if comparing else 1):
            return _ask(turn, documents)
    if not ids or not set(ids) <= by_id.keys() or (comparing and len(ids) < 2):
        return _ask(replace(turn, restricted_ids=ids), documents)
    titles = " / ".join(by_id[i].filename.rsplit(".", 1)[0] for i in ids)
    topic = titles
    marker = LIMIT.search(turn.question)
    if not comparing and marker:
        remainder = clean(turn.question[marker.end():]).strip()
        subject = topic_of(remainder)
        if subject and not re.fullmatch(r"(?:답변|설명|검색|찾아|알려|부탁)(?:해)?\s*(?:줘|주세요|합니다)?", subject):
            if not ATTRIBUTE.fullmatch(remainder):
                topic = subject
    return replace(turn, restricted_ids=ids, topic=topic, focus=asked_attribute(turn.query))


def _comparison_subjects(text: str) -> tuple[str, ...]:
    # 파일명이 아닌 '휴학과 복학의 차이'도 각 주제의 근거를 검색합니다.
    lead = COMPARE.split(text, maxsplit=1)[0]
    parts = re.split(r"(?:과|와|하고|이랑)\s+|\s+(?:및|vs)\s+|,\s*", lead, flags=re.I)
    if len(parts) < 2:
        return ()
    parts[-1] = re.split(r"의\s+|\s+중(?:에서)?\s+", parts[-1], maxsplit=1)[0]
    return tuple(dict.fromkeys(PARTICLES.sub("", p.strip()) for p in parts if p.strip()))


def plan_turn(question: str, state: ConversationState, documents: list[Document], history: list[PastAnswer]) -> Turn:
    text = clean(question)
    turn = Turn(question, question, topic_of(question))
    if GREETING.fullmatch(text):
        return replace(turn, mode="greeting")
    if REFINEMENT.fullmatch(text):
        return replace(turn, mode="refine")

    limit = LIMIT.search(text)
    comparing = bool(COMPARE.search(text) or (EXTREMUM.search(text) and "중" in text and _comparison_subjects(text)))
    if limit:
        before = text[:limit.start()]
        if re.fullmatch(r"(?:전체|모든)\s*(?:등록된\s*)?(?:문서|자료|규정|파일)", before.strip()):
            return replace(turn, exhaustive=bool(comparing or EXTREMUM.search(text)))
        groups = document_mentions(before, documents)
        lookup_only = "에서만" in limit.group() and re.search(r"(?:찾아|검색|참고)", text[limit.end():])
        if DOCUMENT.search(before) or groups or lookup_only:
            return _document_turn(turn, groups, documents, state, history, comparing, False)

    if GLOBAL.search(text):
        return replace(turn, exhaustive=bool(comparing or EXTREMUM.search(text)))

    if state.status == "clarify":
        # 확인 질문에 실제 파일명/약칭으로 답하면 보류했던 질문의 속성을 복원합니다.
        groups = document_mentions(text, documents)
        names = [doc.filename.rsplit(".", 1)[0] for group in groups for doc in group]
        label = _name(re.sub(r"(?:\.pdf)?(?:이요|요)?[.!?]?$", "", text, flags=re.I))
        if label and any(_name(name) == label or _name(name).startswith(label + " ") for name in names):
            marker = LIMIT.search(state.pending_question)
            if marker:
                # 잘못 지정한 이전 파일명만 버리고 사용자가 묻던 내용은 보존합니다.
                before = state.pending_question[:marker.start()]
                earlier_question = before.rpartition("?")[0]
                request = earlier_question + " " + state.pending_question[marker.end():]
            else:
                request = state.current_topic + " " + state.pending_question
            resumed = replace(turn, query=f"{text} {request.strip()}", pending=state.pending_question)
            return _document_turn(resumed, groups, documents, state, history, bool(COMPARE.search(state.pending_question)), True)

    if comparing:
        groups = document_mentions(text, documents)
        subjects = _comparison_subjects(text)
        if subjects and len(groups) < len(subjects) and not re.search(r"\.pdf|문서|파일|설명서", text, re.I):
            return replace(turn, mode="compare", compare_subjects=subjects, focus=asked_attribute(text))
        if groups or subjects or re.search(r"(?:두|이전|해당|그)\s*(?:규정|문서|사업|개)", text):
            return _document_turn(turn, groups, documents, state, history, True, False)
        # 대상이 명시되지 않은 일반 비교 질문에서도 전체 검색을 허용합니다.
        return turn
    if EXTREMUM.search(text):
        return replace(turn, exhaustive=True)

    # 'B 사업은?'처럼 대상만 바뀌면 이전 속성은 살리고 이전 문서 범위는 해제합니다.
    switch = SWITCH.fullmatch(text)
    if switch and state.current_topic and not DEICTIC.search(text):
        subject = switch[1].strip()
        _, found, remainder = state.last_search_query.partition(state.current_topic)
        facet = clean(remainder).lstrip("의 :") if found else ""
        query = (subject + " " + facet).strip()
        ids = tuple(group[0].id for group in document_mentions(subject, documents) if len(group) == 1)
        return replace(turn, query=query, topic=subject, preferred_ids=ids, anchor=subject, focus=facet)

    available = {doc.id for doc in documents}
    if re.search(r"(?:첫\s*번째|처음|두\s*번째)\s*(?:문서|사업|규정)", text):
        ids = list(dict.fromkeys(i for answer in history for i in answer.document_ids if i in available))
        index = 1 if "두" in text else 0
        if len(ids) <= index:
            return _ask(turn, documents)
        doc = next(doc for doc in documents if doc.id == ids[index])
        subject = doc.filename.rsplit(".", 1)[0]
        return replace(turn, query=f"{subject} {text}", topic=subject, preferred_ids=(doc.id,), anchor=subject)

    follow_up = bool(
        ATTRIBUTE.fullmatch(text) or DEICTIC.search(text)
        or re.match(r"^(?:언제까지|몇\s*(?:년|명|회|번)|얼마나|어디에|누가)(?:\s|인가|까지|동안|이나|나|죠|요|$)", text)
        or re.fullmatch(r"(?:필요한|다른|추가)\s*(?:서류|조건|예외|절차)(?:는|도|가)?(?:\s*있(?:나|을까|어요).*)?", text)
    )
    if not follow_up:
        # 특정 사업 식별자가 포함된 독립 질문에서는 다른 사업의 동일한 속성을 근거로 쓰지 않습니다.
        subject = re.match(r"([A-Za-z0-9]+\s*(?:사업|제도|프로그램))", text)
        return replace(turn, anchor=subject[1], focus=asked_attribute(text)) if subject else turn
    if not state.current_topic:
        # 독립적으로 검색할 수 있는 짧은 질문도 허용합니다.
        return _ask(turn, documents) if DEICTIC.search(text) else turn
    if state.status == "clarify":
        return _ask(replace(turn, pending=state.pending_question, restricted_ids=state.active_document_ids), documents)
    referents = state.active_document_ids or state.last_referenced_document_ids
    if DEICTIC.search(text) and len(referents) > 1:
        return _ask(turn, documents, [doc for doc in documents if doc.id in referents])

    turn = replace(
        turn, topic=state.current_topic, query=f"{state.current_topic} {text}", focus=text, anchor=state.current_topic,
        restricted_ids=state.active_document_ids, follow_up=True, rewrite=True,
        preferred_ids=tuple(i for i in state.last_referenced_document_ids if i in available),
    )
    if not set(turn.restricted_ids) <= available:
        return _ask(turn, documents)
    return turn


def restore_state(messages: list, documents: list[Document]) -> ConversationState:
    """기존 채팅의 최근 요청을 재생해 주제를 복원하고 마지막 중단·실패도 보존합니다."""
    state = ConversationState()
    history: list[PastAnswer] = []
    pending = None
    user_message = None
    for message in messages:
        if message["role"] == "user":
            user_message = message
            pending = plan_turn(message["content"], state, documents, history)
            if pending.mode not in {"greeting", "refine"}:
                state = pending.state("incomplete")
        elif pending and user_message:
            completed = recent_answers([user_message, message], documents)
            if completed and pending.mode not in {"greeting", "refine"}:
                ids = completed[0].document_ids
                if len(ids) == 1 and ATTRIBUTE.fullmatch(clean(pending.topic)):
                    name = next(d.filename for d in documents if d.id == ids[0])
                    pending = replace(pending, topic=name.rsplit(".", 1)[0])
                status = "clarify" if pending.mode == "clarify" else "answered" if ids else "no_evidence"
                state = pending.state(status, ids)
            history.extend(completed)
            pending = None
    return state


class Rewrite(BaseModel):
    search_query: str = Field(min_length=1, max_length=1000)


async def rewrite_turn(turn: Turn, state: ConversationState, ollama: OllamaService) -> Turn:
    """재구성 실패나 주제 이탈 시 서버가 만든 주제 포함 검색어를 그대로 사용합니다."""
    if not turn.rewrite:
        return turn
    try:
        result = await ollama.rewrite(turn.question, turn.topic, state.last_search_query, Rewrite.model_json_schema())
        query = Rewrite.model_validate_json(result).search_query.strip()
        terms = set(words(query))
        anchor = set(words(turn.anchor)) - NOISE
        focus = set(words(clean(turn.focus))) - NOISE
        allowed = set(words(" ".join((turn.query, state.last_search_query))))
        question_words = {"몇", "년", "인가요", "무엇인가요", "어떻게", "되나요", "가능한가요", "얼마인가요", "대한", "관련"}
        # 새 인물·기관·숫자를 섞거나 질문 속성을 누락하면 원문과 주제로 만든 검색어를 사용합니다.
        added = terms - allowed - question_words
        if not query or added or not anchor <= terms or (focus and not focus.intersection(terms)):
            return turn
        return replace(turn, query=query)
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as error:
        logger.info("질문 재구성 생략 (%s)", type(error).__name__)
        return turn
