"""Extract actionable excerpts from mail without sending the text to a model."""

from dataclasses import dataclass
import re


FORWARD_SUBJECT = re.compile(r"^(?:\s*(?:re|답장)\s*:\s*)*(?:fw|fwd|전달)\s*:", re.I)
FORWARD_MARKER = re.compile(
    r"^(?:-{2,}\s*)?(?:begin forwarded message|forwarded message|original message|"
    r"전달된 메시지|전달 메일|원본 메일|원본 메시지)(?:\s*[-:：]+)?$", re.I
)
REPLY_MARKER = re.compile(r"^On .+ wrote:\s*$|^.+(?:님이 작성|님이 쓴 글)[:：]\s*$", re.I)
HEADER = re.compile(
    r"^(from|sent|date|to|cc|subject|보낸\s*사람|보낸\s*날짜|받는\s*사람|참조|제목|날짜)\s*[:：]",
    re.I,
)
PHONE = re.compile(
    r"(?<!\d)(?:(?<!\w)(?:mobile|phone|tel|fax|연락처|전화|팩스|[MFT])[.:：]?\s*)?"
    r"(?:(?:\(0\d{1,3}\)|0(?:1[016789]|2|[3-6][1-5]|70|80|50[2-8])|"
    r"\+82[ .-]*(?:\(0\)[ .-]*)?(?:10|11|16|17|18|19|2|[3-6][1-5]|70|80|50[2-8]))"
    r"[ .-]*\d{3,4}[ .-]*\d{4}|1[568]\d{2}[- ]\d{4}|"
    r"\+[1-9]\d{0,2}[ .-]+(?:\(\d{1,4}\)|\d{1,4})[ .-]+\d{2,4}[ .-]+\d{3,4})(?!\d)"
    r"(?:\s*(?:내선|ext\.?|x)\s*\d{1,6})?", re.I
)
CONTACT_LINE = re.compile(
    r"^(?:mobile|phone|tel|fax|휴대\s*전화|연락처|전화|팩스|e-?mail|이메일|[MFT])"
    r"(?:\s*[:：.]\s*|\s+)(?:[+(\d]|\S+@)|^<?[^\s<>]+@[^\s<>]+>?$", re.I
)
SIGNATURE = re.compile(
    r"^(?:--|sent from my .+|\[?서명\]?|(?:best|kind|warm) regards[,]?|regards[,]?|sincerely[,]?|"
    r"(?:이|본)\s*(?:메일|이메일)은\s*지정된.*)$"
    r"|^[가-힣]{2,4}\s*(?:드림|올림|배상)\s*\.?$"
    r"|^[가-힣]{2,4}(?:\s+(?:I|\||[\w가-힣]+(?:팀|본부),?)){0,3}"
    r"\s+(?:책임매니저|책임|선임|수석|팀장|매니저|차장|부장|대리)(?:[\s,|].*)?$",
    re.I,
)
GREETING = re.compile(
    r"^(?:안녕하세요(?:[.,!]?\s*\S{2,10}입니다)?|감사합니다|수고하세요|감사드립니다|"
    r"thanks|thank you|(?:내용\s*)?(?:공유|전달|참조)(?:해\s*)?(?:드립니다|합니다)|"
    r"업무에 참고\s*(?:바랍니다|부탁드립니다)|fyi)[.!。 ]*$", re.I
)
IDENTITY = re.compile(r"^(?:(?:[\w가-힣]+(?:팀|본부)|인젠트)\s+)?[가-힣]{2,4}\s*입니다[.!。 ]*$")
REQUEST = re.compile(
    r"요청|부탁|주시기|주십시오|주세요|바랍니다|회신|제출|송부|검토\s*(?:해|요청)|"
    r"확인\s*(?:해|요청)|\bplease\b|\b(?:submit|respond|reply)\b", re.I
)
DEADLINE = re.compile(
    r"(?:기한|마감|납기)(?:일|일시)?(?:\s*[:：]\s*[^\n.!?]+)?|"
    r"(?:\d{1,4}[./-]\d{1,2}(?:[./-]\d{1,2})?|\d{1,2}\s*월\s*\d{1,2}\s*일|"
    r"\d{1,2}\s*(?:일|시|분)|[월화수목금토일]요일|[월화수목금토일]요?|"
    r"오늘|내일|모레|금일|명일|금주|이번\s*주|다음\s*주|오전|오후|업무\s*종료)"
    r"[^\n.!?]{0,20}?까지|\b(?:deadline|due|EOD|COB)\b", re.I
)


def body_sections(body):
    """Find forwarding boundaries without treating every quote as a new request."""
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    sections = [[]]
    in_headers = False
    for index, raw in enumerate(lines):
        quoted = raw.startswith(">")
        line = raw.lstrip("> ").strip()
        header = HEADER.match(line)
        begins_headers = header and re.fullmatch(r"from|보낸\s*사람", header[1], re.I)
        if FORWARD_MARKER.match(line) or REPLY_MARKER.match(line):
            sections.append([])
            in_headers = True
        elif begins_headers and not in_headers and any(
            HEADER.match(candidate.lstrip("> ").strip()) for candidate in lines[index + 1:index + 4]
        ):
            sections.append([])
            in_headers = True
        elif not (in_headers and header):
            if quoted and len(sections) == 1:
                sections.append([])
            if line:
                sections[-1].append(line)
            in_headers = False
    return sections


def excerpts(lines):
    result = []
    for line in lines:
        if SIGNATURE.search(line):
            break
        if CONTACT_LINE.match(line):
            continue
        cleaned = PHONE.sub(" ", line).strip(" ,;/|")
        for sentence in re.split(r"(?<=[.!?。])\s+", " ".join(cleaned.split())):
            if sentence and not GREETING.fullmatch(sentence) and not IDENTITY.fullmatch(sentence):
                result.append(sentence)
    return list(dict.fromkeys(result))


def relevant_excerpts(subject, body, attached_bodies):
    sections = body_sections(body)
    forwarded = bool(FORWARD_SUBJECT.match(subject) or attached_bodies or any(
        FORWARD_MARKER.match(line.strip().lstrip("> ").strip()) for line in body.splitlines()
    ))
    active = excerpts(sections[0])
    originals = [excerpts(section) for section in sections[1:]] if forwarded else []
    for attached in attached_bodies:
        originals.extend(excerpts(section) for section in body_sections(attached))
    originals = [group for group in originals if group]

    def evidence(group):
        return bool(any(REQUEST.search(line) for line in group)) + bool(
            any(DEADLINE.search(line) for line in group)
        )

    return (max(originals, key=evidence) if originals else active), forwarded


def summarize(subject, body, attached_bodies=()):
    candidates, forwarded = relevant_excerpts(subject, body, attached_bodies)
    result_subject = " ".join(PHONE.sub(" ", subject).split()) or "(제목 없음)"
    if not candidates:
        detail = "전달 원문의 요청과 기한을 확인할 수 없습니다." if forwarded else "요약할 본문이 없습니다."
        return f"{result_subject} — {detail}"

    def relevance(index):
        line = candidates[index]
        return 3 * bool(REQUEST.search(line)) + 4 * bool(DEADLINE.search(line)), -index

    ranked = sorted(range(len(candidates)), key=relevance, reverse=True)
    actionable = [index for index in ranked if relevance(index)[0] > 0]
    chosen = sorted((actionable or ranked)[:3])
    selected = []
    for index in chosen:
        line = candidates[index]
        if len(line) > 160:
            marker = DEADLINE.search(line) or REQUEST.search(line)
            start = max(0, marker.end() - 135) if marker else 0
            line = ("…" if start else "") + line[start:start + 157] + (
                "…" if len(line) > start + 157 else ""
            )
        selected.append(line)
    return f"{result_subject} — {' '.join(selected)}"


ASSIGNEE = re.compile(r"^(?:담당자|담당|assignee)\s*[:：]\s*(?P<value>.+)$", re.I)
DUE_LABEL = re.compile(r"^(?:(?:제출|회신|완료)\s*)?(?:기한|마감|납기|due|deadline)(?:일시?)?\s*[:：]\s*",
                       re.I)
CLOCK = r"(?:오전\s*|오후\s*)?\d{1,2}(?::[0-5]\d|\s*시(?:\s*\d{1,2}\s*분)?)"
DUE_TIME = re.compile(
    r"(?:(?:(?:이번|다음)\s*주\s*)?(?:[월화수목금토일]요일|오늘|내일|모레|금일|명일|"
    r"\d{1,4}[./-]\d{1,2}(?:[./-]\d{1,2})?|\d{1,2}\s*월\s*\d{1,2}\s*일)"
    rf"(?:\s*{CLOCK})?|이번\s*주|다음\s*주|금주|업무\s*종료|\d{{1,2}}\s*일|{CLOCK})\s*까지"
)
REQUEST_FORM = re.compile(
    r"^요청(?:\s*사항)?\s*[:：]\s*\S|요청(?:드립니다|합니다)?[.!?。]?$|"
    r"부탁|주시기|주십시오|주세요|바랍니다|"
    r"\bplease\b|^(?:submit|respond|reply)\b", re.I
)
UNSPECIFIED = re.compile(
    r"(?:(?:미정|미지정|미확정)(?:\s*입니다)?|(?:해당\s*)?없음|추후.*|"
    r"(?:별도\s*)?안내\s*예정|확인\s*(?:중|필요)|TBD|TBA|N/A|[-–—])", re.I
)


@dataclass(frozen=True)
class Evidence:
    value: str
    sentence: str


@dataclass(frozen=True)
class WorkDetails:
    requests: tuple[str, ...]
    assignees: tuple[Evidence, ...]
    deadlines: tuple[Evidence, ...]


def analyze_work(subject, body, attached_bodies=()):
    candidates, _ = relevant_excerpts(subject, body, attached_bodies)
    requests = []
    assignees = []
    deadlines = []
    for index, sentence in enumerate(candidates):
        owner = ASSIGNEE.match(sentence)
        due_label = DUE_LABEL.match(sentence)
        if owner:
            value = owner["value"].rstrip(" .!?。")
            if not UNSPECIFIED.fullmatch(value):
                assignees.append(Evidence(value, sentence))
        elif due_label:
            value = sentence[due_label.end():].rstrip(" .!?。")
            if value and not UNSPECIFIED.fullmatch(value):
                deadlines.append(Evidence(value, sentence))
        elif REQUEST_FORM.search(sentence):
            requests.append(sentence)
            deadlines.extend(Evidence(match[0], sentence) for match in DUE_TIME.finditer(sentence))
        elif requests and candidates[index - 1] == requests[-1]:
            standalone_due = DUE_TIME.fullmatch(sentence.rstrip(" .。"))
            if standalone_due:
                deadlines.append(Evidence(standalone_due[0], sentence))
    return WorkDetails(tuple(requests[:3]), tuple(assignees), tuple(deadlines))


WINDOW_DATE = r"(?:\d{1,2}\s*월\s*\d{1,2}\s*일|\d{1,2}[/.]\d{1,2})"
WINDOW_TIME = r"(?:[01]?\d|2[0-3]):[0-5]\d"
WINDOW_START = re.compile(rf"(?P<date>{WINDOW_DATE})(?:\([월화수목금토일](?:요일)?\))?\s*(?P<time>{WINDOW_TIME})")
WINDOW_END = re.compile(rf"\s*(?:[~～–-]\s*(?:{WINDOW_DATE}\s*)?)?(?P<time>{WINDOW_TIME})")


def support_window_summary(subject, candidates):
    body = " ".join(candidates)
    if not (re.search(r"DR\s*전환", f"{subject} {body}", re.I)
            and re.search(r"(?:오픈채팅방|단톡방|단체대화방).{0,130}참여", body)
            and re.search(r"(?:문제|장애).{0,45}(?:경우(?:에)?|때|시에)\s*만.{0,30}지원", body)):
        return ()

    action = "담당 엔지니어 오픈채팅방 입장 요청. 서비스 정지·시작 중 문제가 생길 때만 지원."
    if not re.search(r"서비스\s*정지\s*(?:및|·|/|와)?\s*시작", body):
        action = "담당 엔지니어 오픈채팅방 입장 요청. 문제가 생길 때만 지원."
    if re.search(r"(?:사전|지금\s*부터|미리).{0,65}(?:참여|입장)|(?:참여|입장).{0,25}지금\s*부터", body):
        action = action.replace("오픈채팅방 입장", "오픈채팅방 사전 입장")

    korea = re.search(r"(?:🇰🇷\s*)?한국(?:\s*(?:시간|기준))?\s*[:：|]?\s*[★*]*\s*(?=\d)", body)
    scope = body[korea.end():] if korea else body
    start = WINDOW_START.search(scope)
    if not start:
        return (action,)
    rest = scope[start.end():].lstrip(" *|")
    end_with_date = WINDOW_START.match(rest)
    end = end_with_date or WINDOW_END.match(rest)
    if not end:
        return (action,)
    date = re.findall(r"\d+", start["date"])
    when = f"{int(date[0])}/{int(date[1])} {start['time']}"
    if end_with_date and end["date"] != start["date"]:
        end_date = re.findall(r"\d+", end["date"])
        when += f"~{int(end_date[0])}/{int(end_date[1])} {end['time']}"
    else:
        when += f"~{end['time']}"
    zone = " (한국 시간)" if korea else ""
    return (f"{when}{zone} DR 전환 작업 예정.", action)
